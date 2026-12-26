package main

import (
	"archive/tar"
	"bytes"
	"context"
	"debug/macho"
	"encoding/binary"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net/http"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	apfs "github.com/blacktop/go-apfs"
	"github.com/blacktop/go-apfs/types"
	"github.com/klauspost/compress/zstd"
)

const (
	blockSize         = 4096
	tartDiskMediaType = "application/vnd.cirruslabs.tart.disk.v2+zstd"
)

var (
	// Apple APFS GPT Partition Type GUID: 7C3457EF-0000-11AA-AA11-00306543ECAC (mixed-endian)
	apfsGPTGUID = [16]byte{0xEF, 0x57, 0x34, 0x7C, 0x00, 0x00, 0xAA, 0x11, 0xAA, 0x11, 0x00, 0x30, 0x65, 0x43, 0xEC, 0xAC}
)

type ociManifest struct {
	Layers []ociLayer `json:"layers"`
}

type ociLayer struct {
	MediaType   string            `json:"mediaType"`
	Digest      string            `json:"digest"`
	Size        int64             `json:"size"`
	Annotations map[string]string `json:"annotations"`
}

type chunkSpec struct {
	index            int
	digest           string
	compressedSize   int64
	uncompressedSize int64
	offset           int64
}

type tartReaderAt struct {
	repo       string
	chunks     []chunkSpec
	totalSize  int64
	cacheDir   string
	maxCached  int
	httpClient *http.Client

	mu          sync.Mutex
	token       string
	tokenExpiry time.Time
	files       map[int]*os.File
	lru         []int
	inflight    map[int]*sync.Cond
	downloads   int
	dlBytes     int64
}

func newTartReaderAt(repo string, layers []ociLayer, cacheDir string, maxCached int) (*tartReaderAt, error) {
	if err := os.MkdirAll(cacheDir, 0o755); err != nil {
		return nil, err
	}
	var chunks []chunkSpec
	var off int64
	for _, l := range layers {
		if l.MediaType != tartDiskMediaType {
			continue
		}
		usize, err := strconv.ParseInt(l.Annotations["org.cirruslabs.tart.uncompressed-size"], 10, 64)
		if err != nil || usize <= 0 {
			return nil, fmt.Errorf("layer %s missing valid uncompressed-size annotation", l.Digest)
		}
		chunks = append(chunks, chunkSpec{
			index:            len(chunks),
			digest:           l.Digest,
			compressedSize:   l.Size,
			uncompressedSize: usize,
			offset:           off,
		})
		off += usize
	}
	if len(chunks) == 0 {
		return nil, fmt.Errorf("no Tart disk layers found in manifest")
	}
	return &tartReaderAt{
		repo:       repo,
		chunks:     chunks,
		totalSize:  off,
		cacheDir:   cacheDir,
		maxCached:  maxCached,
		httpClient: &http.Client{Timeout: 5 * time.Minute},
		files:      make(map[int]*os.File),
		inflight:   make(map[int]*sync.Cond),
	}, nil
}

func (t *tartReaderAt) Close() {
	t.mu.Lock()
	defer t.mu.Unlock()
	for _, f := range t.files {
		_ = f.Close()
	}
	t.files = map[int]*os.File{}
}

func fetchGHCRToken(client *http.Client, repo string) (string, error) {
	u := fmt.Sprintf("https://ghcr.io/token?scope=repository:%s:pull", repo)
	resp, err := client.Get(u)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		return "", fmt.Errorf("ghcr token HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(b)))
	}
	var doc struct {
		Token string `json:"token"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&doc); err != nil {
		return "", err
	}
	return doc.Token, nil
}

func (t *tartReaderAt) getToken() (string, error) {
	t.mu.Lock()
	if t.token != "" && time.Now().Before(t.tokenExpiry) {
		tok := t.token
		t.mu.Unlock()
		return tok, nil
	}
	t.mu.Unlock()

	tok, err := fetchGHCRToken(t.httpClient, t.repo)
	if err != nil {
		return "", err
	}
	t.mu.Lock()
	t.token = tok
	t.tokenExpiry = time.Now().Add(4 * time.Minute)
	t.mu.Unlock()
	return tok, nil
}

func (t *tartReaderAt) touchLRU(idx int) {
	for i, v := range t.lru {
		if v == idx {
			t.lru = append(t.lru[:i], t.lru[i+1:]...)
			break
		}
	}
	t.lru = append(t.lru, idx)
	for t.maxCached > 0 && len(t.lru) > t.maxCached {
		evict := t.lru[0]
		t.lru = t.lru[1:]
		if f, ok := t.files[evict]; ok {
			_ = f.Close()
			delete(t.files, evict)
		}
		_ = os.Remove(filepath.Join(t.cacheDir, fmt.Sprintf("chunk-%04d.bin", evict)))
	}
}

func (t *tartReaderAt) getChunkFile(idx int) (*os.File, error) {
	p := filepath.Join(t.cacheDir, fmt.Sprintf("chunk-%04d.bin", idx))
	t.mu.Lock()
	for {
		if f, ok := t.files[idx]; ok {
			t.touchLRU(idx)
			t.mu.Unlock()
			return f, nil
		}
		if st, err := os.Stat(p); err == nil && st.Size() == t.chunks[idx].uncompressedSize {
			f, err := os.Open(p)
			if err == nil {
				t.files[idx] = f
				t.touchLRU(idx)
				t.mu.Unlock()
				return f, nil
			}
		}
		if cond, busy := t.inflight[idx]; busy {
			cond.Wait()
			continue
		}
		cond := sync.NewCond(&t.mu)
		t.inflight[idx] = cond
		t.mu.Unlock()

		err := t.downloadChunk(idx, p)

		t.mu.Lock()
		delete(t.inflight, idx)
		cond.Broadcast()
		if err != nil {
			t.mu.Unlock()
			return nil, err
		}
		f, err := os.Open(p)
		if err != nil {
			t.mu.Unlock()
			return nil, err
		}
		t.files[idx] = f
		t.touchLRU(idx)
		t.mu.Unlock()
		return f, nil
	}
}

func (t *tartReaderAt) downloadChunk(idx int, dst string) error {
	ch := t.chunks[idx]
	tmp := dst + ".part"
	var lastErr error
	for attempt := 0; attempt < 4; attempt++ {
		if attempt > 0 {
			time.Sleep(time.Duration(attempt*2) * time.Second)
		}
		tok, err := t.getToken()
		if err != nil {
			lastErr = err
			continue
		}
		u := fmt.Sprintf("https://ghcr.io/v2/%s/blobs/%s", t.repo, ch.digest)
		req, err := http.NewRequestWithContext(context.Background(), http.MethodGet, u, nil)
		if err != nil {
			return err
		}
		req.Header.Set("Authorization", "Bearer "+tok)
		resp, err := t.httpClient.Do(req)
		if err != nil {
			lastErr = err
			continue
		}
		if resp.StatusCode == 401 {
			resp.Body.Close()
			t.mu.Lock()
			t.token = ""
			t.mu.Unlock()
			lastErr = fmt.Errorf("HTTP 401")
			continue
		}
		if resp.StatusCode != 200 {
			b, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
			resp.Body.Close()
			lastErr = fmt.Errorf("chunk %d HTTP %d: %s", idx, resp.StatusCode, strings.TrimSpace(string(b)))
			continue
		}
		dec, err := zstd.NewReader(resp.Body)
		if err != nil {
			resp.Body.Close()
			lastErr = err
			continue
		}
		out, err := os.Create(tmp)
		if err != nil {
			dec.Close()
			resp.Body.Close()
			return err
		}
		n, copyErr := io.Copy(out, dec)
		dec.Close()
		resp.Body.Close()
		closeErr := out.Close()
		if copyErr != nil || closeErr != nil || n != ch.uncompressedSize {
			_ = os.Remove(tmp)
			lastErr = fmt.Errorf("chunk %d decode mismatch: got %d want %d (copy=%v close=%v)", idx, n, ch.uncompressedSize, copyErr, closeErr)
			continue
		}
		if err := os.Rename(tmp, dst); err != nil {
			_ = os.Remove(tmp)
			return err
		}
		t.mu.Lock()
		t.downloads++
		t.dlBytes += ch.compressedSize
		dlCount := t.downloads
		dlMB := float64(t.dlBytes) / (1024 * 1024)
		t.mu.Unlock()
		fmt.Fprintf(os.Stderr, "[tart-extract] fetched chunk %d/%d (%.1f MiB compressed; total %d chunks / %.1f MiB)\n",
			idx, len(t.chunks), float64(ch.compressedSize)/(1024*1024), dlCount, dlMB)
		return nil
	}
	return fmt.Errorf("failed to download chunk %d after retries: %w", idx, lastErr)
}

func (t *tartReaderAt) findChunk(off int64) int {
	lo, hi := 0, len(t.chunks)-1
	for lo <= hi {
		mid := (lo + hi) / 2
		ch := t.chunks[mid]
		if off < ch.offset {
			hi = mid - 1
		} else if off >= ch.offset+ch.uncompressedSize {
			lo = mid + 1
		} else {
			return mid
		}
	}
	return -1
}

func (t *tartReaderAt) ReadAt(p []byte, off int64) (int, error) {
	if off < 0 || off >= t.totalSize {
		return 0, io.EOF
	}
	total := 0
	for total < len(p) && off < t.totalSize {
		idx := t.findChunk(off)
		if idx < 0 {
			return total, io.EOF
		}
		ch := t.chunks[idx]
		f, err := t.getChunkFile(idx)
		if err != nil {
			return total, err
		}
		inChunkOff := off - ch.offset
		avail := ch.uncompressedSize - inChunkOff
		want := int64(len(p) - total)
		if want > avail {
			want = avail
		}
		n, err := f.ReadAt(p[total:total+int(want)], inChunkOff)
		total += n
		off += int64(n)
		if err != nil && err != io.EOF {
			return total, err
		}
		if n == 0 {
			break
		}
	}
	if total < len(p) {
		return total, io.EOF
	}
	return total, nil
}

type sectionReaderAt struct {
	r    io.ReaderAt
	base int64
	size int64
}

func (s *sectionReaderAt) ReadAt(p []byte, off int64) (int, error) {
	if off < 0 || off >= s.size {
		return 0, io.EOF
	}
	if int64(len(p)) > s.size-off {
		p = p[:s.size-off]
	}
	return s.r.ReadAt(p, s.base+off)
}

func findAPFSPartition(r io.ReaderAt, totalSize int64) (int64, int64, error) {
	// First check if offset 0 is already a bare APFS container (e.g. raw partition image)
	head := make([]byte, blockSize)
	if _, err := r.ReadAt(head, 0); err == nil && string(head[32:36]) == types.NX_MAGIC {
		return 0, totalSize, nil
	}
	// Otherwise scan GPT (both 512-byte and 4096-byte logical sectors)
	for _, sectorSize := range []int64{512, 4096} {
		hdr := make([]byte, sectorSize)
		if _, err := r.ReadAt(hdr, sectorSize); err != nil {
			continue
		}
		if string(hdr[0:8]) != "EFI PART" {
			continue
		}
		partLBA := binary.LittleEndian.Uint64(hdr[72:80])
		numEntries := binary.LittleEndian.Uint32(hdr[80:84])
		entrySize := binary.LittleEndian.Uint32(hdr[84:88])
		if entrySize < 128 || numEntries == 0 || numEntries > 1024 {
			continue
		}
		table := make([]byte, int64(numEntries)*int64(entrySize))
		if _, err := r.ReadAt(table, int64(partLBA)*sectorSize); err != nil {
			return 0, 0, err
		}
		var bestStart, bestSize int64
		for i := uint32(0); i < numEntries; i++ {
			e := table[i*entrySize : (i+1)*entrySize]
			var guid [16]byte
			copy(guid[:], e[0:16])
			if guid == apfsGPTGUID {
				firstLBA := binary.LittleEndian.Uint64(e[32:40])
				lastLBA := binary.LittleEndian.Uint64(e[40:48])
				if lastLBA >= firstLBA {
					start := int64(firstLBA) * sectorSize
					sz := int64(lastLBA-firstLBA+1) * sectorSize
					if sz > bestSize {
						bestStart, bestSize = start, sz
					}
				}
			}
		}
		if bestSize > 0 {
			return bestStart, bestSize, nil
		}
	}
	return 0, 0, fmt.Errorf("no APFS partition found in GPT or offset 0")
}

type singleVolumeReaderAt struct {
	base      io.ReaderAt
	overrides map[int64][]byte
}

func (s *singleVolumeReaderAt) ReadAt(p []byte, off int64) (int, error) {
	if ov, ok := s.overrides[off]; ok && len(p) == blockSize {
		copy(p, ov)
		return blockSize, nil
	}
	return s.base.ReadAt(p, off)
}

func openSingleVolumeReader(part io.ReaderAt, partSize int64, volOID uint64) (*apfs.Reader, error) {
	blk0 := make([]byte, blockSize)
	if _, err := part.ReadAt(blk0, 0); err != nil {
		return nil, err
	}
	if string(blk0[32:36]) != types.NX_MAGIC {
		return nil, fmt.Errorf("not an APFS container at offset 0")
	}
	count := uint64(binary.LittleEndian.Uint32(blk0[104:]))
	base := binary.LittleEndian.Uint64(blk0[112:])

	patchNXSB := func(src []byte) []byte {
		out := make([]byte, blockSize)
		copy(out, src)
		binary.LittleEndian.PutUint64(out[184:], volOID)
		for i := 1; i < types.NX_MAX_FILE_SYSTEMS; i++ {
			binary.LittleEndian.PutUint64(out[184+i*8:], 0)
		}
		csum := types.CreateChecksum(out[8:])
		binary.LittleEndian.PutUint64(out[0:8], csum)
		return out
	}

	overrides := map[int64][]byte{0: patchNXSB(blk0)}
	cand := make([]byte, blockSize)
	for i := uint64(0); i < count; i++ {
		off := int64(base+i) * blockSize
		if _, err := part.ReadAt(cand, off); err != nil {
			return nil, err
		}
		if string(cand[32:36]) == types.NX_MAGIC && types.VerifyChecksum(cand) {
			overrides[off] = patchNXSB(cand)
		}
	}
	return apfs.OpenReader(&singleVolumeReaderAt{base: part, overrides: overrides}, partSize)
}

func listContainerVolumeOIDs(part io.ReaderAt) ([]uint64, error) {
	blk0 := make([]byte, blockSize)
	if _, err := part.ReadAt(blk0, 0); err != nil {
		return nil, err
	}
	if string(blk0[32:36]) != types.NX_MAGIC {
		return nil, fmt.Errorf("not an APFS container")
	}
	count := uint64(binary.LittleEndian.Uint32(blk0[104:]))
	base := binary.LittleEndian.Uint64(blk0[112:])
	best := blk0
	bestXid := binary.LittleEndian.Uint64(blk0[16:])
	cand := make([]byte, blockSize)
	for i := uint64(0); i < count; i++ {
		off := int64(base+i) * blockSize
		if _, err := part.ReadAt(cand, off); err != nil {
			return nil, err
		}
		if string(cand[32:36]) == types.NX_MAGIC && types.VerifyChecksum(cand) {
			if xid := binary.LittleEndian.Uint64(cand[16:]); xid > bestXid {
				best = append([]byte(nil), cand...)
				bestXid = xid
			}
		}
	}
	var oids []uint64
	for i := 0; i < types.NX_MAX_FILE_SYSTEMS; i++ {
		if oid := binary.LittleEndian.Uint64(best[184+i*8:]); oid != 0 {
			oids = append(oids, oid)
		}
	}
	return oids, nil
}

func shouldSkipXcodePath(tarRel string) bool {
	if strings.HasPrefix(tarRel, "Applications/Xcode.app/Contents/Developer/Platforms/") {
		rest := strings.TrimPrefix(tarRel, "Applications/Xcode.app/Contents/Developer/Platforms/")
		plat := strings.SplitN(rest, "/", 2)[0]
		switch plat {
		case "WatchOS.platform", "WatchSimulator.platform",
			"AppleTVOS.platform", "AppleTVSimulator.platform",
			"XROS.platform", "XRSimulator.platform",
			"DriverKit.platform":
			return true
		}
		if strings.Contains(rest, "/DeviceSupport/") {
			return true
		}
	}
	if strings.HasPrefix(tarRel, "Applications/Xcode.app/Contents/Applications/") {
		rest := strings.TrimPrefix(tarRel, "Applications/Xcode.app/Contents/Applications/")
		app := strings.SplitN(rest, "/", 2)[0]
		if app != "" && app != "Icon Composer.app" {
			return true
		}
	}
	if strings.HasPrefix(tarRel, "Applications/Xcode.app/Contents/PlugIns/IDEDocumentation.framework") ||
		strings.Contains(tarRel, "/DocumentationCache/") ||
		strings.HasPrefix(tarRel, "Applications/Xcode.app/Contents/Resources/Packages/") {
		return true
	}
	return false
}

// thinFatToArm64 checks if f is a universal Mach-O binary containing an arm64 slice;
// if so, returns a ReaderAt + size for just the arm64 slice (cutting x86_64 bloat ~50%).
func thinFatToArm64(f *apfs.File) (io.ReaderAt, int64, bool) {
	if f.Size < 28 {
		return f, f.Size, false
	}
	var magic [4]byte
	if _, err := f.ReadAt(magic[:], 0); err != nil {
		return f, f.Size, false
	}
	if magic != [4]byte{0xca, 0xfe, 0xba, 0xbe} && magic != [4]byte{0xbe, 0xba, 0xfe, 0xca} &&
		magic != [4]byte{0xca, 0xfe, 0xba, 0xbf} && magic != [4]byte{0xbf, 0xba, 0xfe, 0xca} {
		return f, f.Size, false
	}
	ff, err := macho.NewFatFile(f)
	if err != nil || len(ff.Arches) <= 1 {
		return f, f.Size, false
	}
	defer ff.Close()
	for _, a := range ff.Arches {
		if a.Cpu == macho.CpuArm64 {
			return &sectionReaderAt{r: f, base: int64(a.Offset), size: int64(a.Size)}, int64(a.Size), true
		}
	}
	return f, f.Size, false
}

func streamSubtreeToTar(r *apfs.Reader, tw *tar.Writer, apfsPath, tarPrefix string, skipFn func(string) bool, thinArm64 bool) (int, int64, int, error) {
	entry, err := r.Lookup(apfsPath)
	if err != nil {
		return 0, 0, 0, err
	}
	var fileCount, thinnedCount int
	var byteCount int64
	var walk func(tarRel string, e apfs.Entry) error
	walk = func(tarRel string, e apfs.Entry) error {
		clean := strings.TrimPrefix(tarRel, "/")
		if skipFn != nil && skipFn(clean) {
			return nil
		}
		switch e.Type {
		case uint16(types.DT_DIR):
			hdr := &tar.Header{
				Name:     clean + "/",
				Typeflag: tar.TypeDir,
				Mode:     0o755,
				Uid:      0,
				Gid:      0,
				Uname:    "root",
				Gname:    "wheel",
				ModTime:  time.Unix(1700000000, 0),
			}
			if err := tw.WriteHeader(hdr); err != nil {
				return err
			}
			entries, err := r.ReadDirID(e.ID)
			if err != nil {
				return fmt.Errorf("readdir %s: %w", clean, err)
			}
			sort.Slice(entries, func(i, j int) bool { return entries[i].Name < entries[j].Name })
			for _, child := range entries {
				if child.Name == "." || child.Name == ".." {
					continue
				}
				if err := walk(path.Join(clean, child.Name), child); err != nil {
					return err
				}
			}
		case uint16(types.DT_LNK):
			target, err := r.Readlink(e.ID)
			if err != nil {
				return fmt.Errorf("readlink %s: %w", clean, err)
			}
			hdr := &tar.Header{
				Name:     clean,
				Typeflag: tar.TypeSymlink,
				Linkname: target,
				Mode:     0o755,
				Uid:      0,
				Gid:      0,
				Uname:    "root",
				Gname:    "wheel",
				ModTime:  time.Unix(1700000000, 0),
			}
			if err := tw.WriteHeader(hdr); err != nil {
				return err
			}
			fileCount++
		case uint16(types.DT_REG):
			f, err := r.OpenFileID(e.ID)
			if err != nil {
				return fmt.Errorf("open %s: %w", clean, err)
			}
			var src io.ReaderAt = f
			size := f.Size
			if thinArm64 {
				var thinned bool
				src, size, thinned = thinFatToArm64(f)
				if thinned {
					thinnedCount++
				}
			}
			mode := int64(f.Mode.Perm())
			if mode == 0 {
				mode = 0o644
			}
			hdr := &tar.Header{
				Name:     clean,
				Typeflag: tar.TypeReg,
				Size:     size,
				Mode:     mode,
				Uid:      0,
				Gid:      0,
				Uname:    "root",
				Gname:    "wheel",
				ModTime:  time.Unix(1700000000, 0),
			}
			if err := tw.WriteHeader(hdr); err != nil {
				return err
			}
			sr := io.NewSectionReader(src, 0, size)
			if _, err := io.Copy(tw, sr); err != nil {
				return fmt.Errorf("copy %s: %w", clean, err)
			}
			fileCount++
			byteCount += size
			if fileCount%2500 == 0 {
				fmt.Fprintf(os.Stderr, "[tart-extract] packed %d files (%.1f MiB)...\n", fileCount, float64(byteCount)/(1024*1024))
			}
		}
		return nil
	}
	if err := walk(tarPrefix, entry); err != nil {
		return fileCount, byteCount, thinnedCount, err
	}
	return fileCount, byteCount, thinnedCount, nil
}

func resolveAutoTag(client *http.Client, repo string) (string, string, error) {
	tok, err := fetchGHCRToken(client, repo)
	if err != nil {
		return "", "", err
	}
	req, _ := http.NewRequest(http.MethodGet, fmt.Sprintf("https://ghcr.io/v2/%s/tags/list", repo), nil)
	req.Header.Set("Authorization", "Bearer "+tok)
	resp, err := client.Do(req)
	if err != nil {
		return "", "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return "", "", fmt.Errorf("tags/list HTTP %d", resp.StatusCode)
	}
	var doc struct {
		Tags []string `json:"tags"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&doc); err != nil {
		return "", "", err
	}
	re := regexp.MustCompile(`^(\d+)\.(\d+)(?:\.(\d+))?-xcode(\d+)(?:\.(\d+))?$`)
	type cand struct {
		tag   string
		xcVer string
		key   [5]int
	}
	var matches []cand
	for _, t := range doc.Tags {
		m := re.FindStringSubmatch(t)
		if m == nil {
			continue
		}
		atoi := func(s string) int {
			if s == "" {
				return 0
			}
			v, _ := strconv.Atoi(s)
			return v
		}
		xcMaj, xcMin := atoi(m[4]), atoi(m[5])
		xcVer := fmt.Sprintf("%d.%d", xcMaj, xcMin)
		matches = append(matches, cand{
			tag:   t,
			xcVer: xcVer,
			key:   [5]int{xcMaj, xcMin, atoi(m[1]), atoi(m[2]), atoi(m[3])},
		})
	}
	if len(matches) == 0 {
		return "", "", fmt.Errorf("no stable <macos>-xcode<ver> tags found in %s", repo)
	}
	sort.Slice(matches, func(i, j int) bool {
		for k := 0; k < 5; k++ {
			if matches[i].key[k] != matches[j].key[k] {
				return matches[i].key[k] < matches[j].key[k]
			}
		}
		return false
	})
	best := matches[len(matches)-1]
	return best.tag, best.xcVer, nil
}

func fetchManifest(client *http.Client, repo, tag string) (*ociManifest, string, error) {
	tok, err := fetchGHCRToken(client, repo)
	if err != nil {
		return nil, "", err
	}
	req, _ := http.NewRequest(http.MethodGet, fmt.Sprintf("https://ghcr.io/v2/%s/manifests/%s", repo, tag), nil)
	req.Header.Set("Authorization", "Bearer "+tok)
	req.Header.Set("Accept", "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json")
	resp, err := client.Do(req)
	if err != nil {
		return nil, "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		return nil, "", fmt.Errorf("manifest HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(b)))
	}
	digest := resp.Header.Get("Docker-Content-Digest")
	var m ociManifest
	if err := json.NewDecoder(resp.Body).Decode(&m); err != nil {
		return nil, "", err
	}
	return &m, digest, nil
}

func readSmallFile(r *apfs.Reader, apfsPath string) ([]byte, error) {
	e, err := r.Lookup(apfsPath)
	if err != nil {
		return nil, err
	}
	f, err := r.OpenFileID(e.ID)
	if err != nil {
		return nil, err
	}
	buf := make([]byte, f.Size)
	_, err = io.ReadFull(io.NewSectionReader(f, 0, f.Size), buf)
	return buf, err
}

func openTarOutput(outPath string) (*tar.Writer, func() error, error) {
	if outPath == "-" {
		tw := tar.NewWriter(os.Stdout)
		return tw, tw.Close, nil
	}
	f, err := os.Create(outPath)
	if err != nil {
		return nil, nil, err
	}
	tw := tar.NewWriter(f)
	return tw, func() error {
		e1 := tw.Close()
		e2 := f.Close()
		if e1 != nil {
			return e1
		}
		return e2
	}, nil
}

func runLocalMetalImg(imgPath, outTar string) error {
	f, err := os.Open(imgPath)
	if err != nil {
		return err
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return err
	}
	partStart, partSize, err := findAPFSPartition(f, st.Size())
	if err != nil {
		return fmt.Errorf("metal img APFS partition: %w", err)
	}
	part := &sectionReaderAt{r: f, base: partStart, size: partSize}
	oids, err := listContainerVolumeOIDs(part)
	if err != nil {
		return err
	}
	var metalReader *apfs.Reader
	for _, oid := range oids {
		r, err := openSingleVolumeReader(part, partSize, oid)
		if err != nil {
			continue
		}
		if _, err := r.Lookup("/Metal.xctoolchain"); err == nil {
			metalReader = r
			break
		}
	}
	if metalReader == nil {
		return fmt.Errorf("Metal.xctoolchain not found in %s", imgPath)
	}
	tw, closeFn, err := openTarOutput(outTar)
	if err != nil {
		return err
	}
	defer closeFn()

	const dstPrefix = "Applications/Xcode.app/Contents/Developer/Toolchains/Metal.xctoolchain"
	fc, bc, thinned, err := streamSubtreeToTar(metalReader, tw, "/Metal.xctoolchain", dstPrefix, nil, true)
	if err != nil {
		return err
	}
	// Add /Library/Developer/Toolchains/Metal.xctoolchain symlink
	for _, dir := range []string{"Library/", "Library/Developer/", "Library/Developer/Toolchains/"} {
		_ = tw.WriteHeader(&tar.Header{
			Name: dir, Typeflag: tar.TypeDir, Mode: 0o755, Uid: 0, Gid: 0, Uname: "root", Gname: "wheel",
			ModTime: time.Unix(1700000000, 0),
		})
	}
	if err := tw.WriteHeader(&tar.Header{
		Name:     "Library/Developer/Toolchains/Metal.xctoolchain",
		Typeflag: tar.TypeSymlink,
		Linkname: "/" + dstPrefix,
		Mode:     0o755, Uid: 0, Gid: 0, Uname: "root", Gname: "wheel",
		ModTime: time.Unix(1700000000, 0),
	}); err != nil {
		return err
	}
	fmt.Fprintf(os.Stderr, "[tart-extract] Metal.xctoolchain COMPLETE: %d files (%d arm64-thinned), %.2f GiB uncompressed\n",
		fc, thinned, float64(bc)/(1024*1024*1024))
	return closeFn()
}

func main() {
	repo := flag.String("repo", "minimillionaire/macos-golden-gate-slim-xcode", "GHCR repository")
	tag := flag.String("tag", "auto", "Tag name or 'auto' for latest stable Xcode tag")
	cacheDir := flag.String("cache-dir", "/tmp/tart-chunk-cache", "Directory to cache decompressed 512 MiB chunks")
	maxChunks := flag.Int("max-cache-chunks", 70, "Max cached 512 MiB chunks (0 = unlimited)")
	resolveOnly := flag.Bool("resolve-tag", false, "Print resolved tag, Xcode version, and manifest digest as JSON and exit")
	probe := flag.Bool("probe", false, "Probe GPT/APFS volumes and inspect Xcode + MetalToolchain paths")
	outTar := flag.String("out-tar", "", "Write trimmed Xcode + PrivateFrameworks + Apple + Icon Composer tar stream ('-' for stdout)")
	outMetalDmg := flag.String("out-metal-dmg", "", "Extract MetalToolchain Restore/*.dmg from the Tart image to this path")
	localMetalImg := flag.String("local-metal-img", "", "Extract arm64-thinned Metal.xctoolchain from a local raw APFS image into --out-tar")
	flag.Parse()

	if *localMetalImg != "" {
		if *outTar == "" {
			fmt.Fprintf(os.Stderr, "error: --local-metal-img requires --out-tar\n")
			os.Exit(1)
		}
		if err := runLocalMetalImg(*localMetalImg, *outTar); err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			os.Exit(1)
		}
		return
	}

	hc := &http.Client{Timeout: 2 * time.Minute}
	resolvedTag := *tag
	xcVer := ""
	if resolvedTag == "auto" || resolvedTag == "" {
		var err error
		resolvedTag, xcVer, err = resolveAutoTag(hc, *repo)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error resolving auto tag: %v\n", err)
			os.Exit(1)
		}
	} else {
		re := regexp.MustCompile(`xcode(\d+(?:\.\d+)?)`)
		if m := re.FindStringSubmatch(resolvedTag); m != nil {
			xcVer = m[1]
		}
	}

	manifest, digest, err := fetchManifest(hc, *repo, resolvedTag)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error fetching manifest for %s:%s: %v\n", *repo, resolvedTag, err)
		os.Exit(1)
	}

	if *resolveOnly {
		_ = json.NewEncoder(os.Stdout).Encode(map[string]string{
			"repo":          *repo,
			"tag":           resolvedTag,
			"xcode_version": xcVer,
			"digest":        digest,
		})
		return
	}

	fmt.Fprintf(os.Stderr, "[tart-extract] target %s:%s (xcode=%s, digest=%s)\n", *repo, resolvedTag, xcVer, digest)
	tr, err := newTartReaderAt(*repo, manifest.Layers, *cacheDir, *maxChunks)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error init reader: %v\n", err)
		os.Exit(1)
	}
	defer tr.Close()

	partStart, partSize, err := findAPFSPartition(tr, tr.totalSize)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error finding APFS partition: %v\n", err)
		os.Exit(1)
	}
	fmt.Fprintf(os.Stderr, "[tart-extract] APFS partition at offset %d (%.2f GiB)\n", partStart, float64(partSize)/(1024*1024*1024))

	part := &sectionReaderAt{r: tr, base: partStart, size: partSize}
	oids, err := listContainerVolumeOIDs(part)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error listing APFS volumes: %v\n", err)
		os.Exit(1)
	}
	fmt.Fprintf(os.Stderr, "[tart-extract] found %d APFS volumes: %v\n", len(oids), oids)

	var dataReader *apfs.Reader
	var xcodeAppPath string
	for _, oid := range oids {
		r, err := openSingleVolumeReader(part, partSize, oid)
		if err != nil {
			fmt.Fprintf(os.Stderr, "[tart-extract] volume oid=%d open error: %v\n", oid, err)
			continue
		}
		if appDir, err := r.Lookup("/Applications"); err == nil && appDir.Type == uint16(types.DT_DIR) {
			apps, _ := r.ReadDirID(appDir.ID)
			for _, a := range apps {
				if strings.HasPrefix(a.Name, "Xcode") && strings.HasSuffix(a.Name, ".app") && a.Type == uint16(types.DT_DIR) {
					xcodeAppPath = "/Applications/" + a.Name
				}
			}
			if xcodeAppPath != "" {
				fmt.Fprintf(os.Stderr, "[tart-extract] selected Data volume oid=%d (%s)\n", oid, xcodeAppPath)
				dataReader = r
				break
			}
		}
	}
	if dataReader == nil {
		fmt.Fprintf(os.Stderr, "error: no APFS volume containing /Applications/Xcode*.app found\n")
		os.Exit(1)
	}

	if vp, err := readSmallFile(dataReader, xcodeAppPath+"/Contents/version.plist"); err == nil {
		fmt.Fprintf(os.Stderr, "=== %s/Contents/version.plist ===\n%s\n", xcodeAppPath, bytes.TrimSpace(vp))
	}

	if *probe {
		for _, p := range []string{
			xcodeAppPath + "/Contents/Developer/Platforms",
			xcodeAppPath + "/Contents/Applications",
			"/Library/Developer/PrivateFrameworks",
			"/Library/Apple",
			"/System/Library/AssetsV2/com_apple_MobileAsset_MetalToolchain",
		} {
			e, err := dataReader.Lookup(p)
			if err != nil {
				fmt.Printf("[missing] %s (%v)\n", p, err)
				continue
			}
			if e.Type == uint16(types.DT_DIR) {
				children, _ := dataReader.ReadDirID(e.ID)
				names := make([]string, 0, len(children))
				for _, c := range children {
					if c.Name != "." && c.Name != ".." {
						names = append(names, c.Name)
					}
				}
				sort.Strings(names)
				fmt.Printf("[dir] %s (%d items): %v\n", p, len(names), names)
			}
		}
		return
	}

	if *outTar != "" {
		tw, closeFn, err := openTarOutput(*outTar)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error creating %s: %v\n", *outTar, err)
			os.Exit(1)
		}
		type rootSpec struct {
			src string
			dst string
		}
		roots := []rootSpec{
			{src: xcodeAppPath, dst: "Applications/Xcode.app"},
			{src: "/Library/Developer/PrivateFrameworks", dst: "Library/Developer/PrivateFrameworks"},
			{src: "/Library/Apple", dst: "Library/Apple"},
		}
		totalFiles := 0
		var totalBytes int64
		for _, rp := range roots {
			fmt.Fprintf(os.Stderr, "[tart-extract] streaming %s -> %s...\n", rp.src, rp.dst)
			fc, bc, _, err := streamSubtreeToTar(dataReader, tw, rp.src, rp.dst, shouldSkipXcodePath, false)
			if err != nil {
				fmt.Fprintf(os.Stderr, "error streaming %s: %v\n", rp.src, err)
				os.Exit(1)
			}
			totalFiles += fc
			totalBytes += bc
			fmt.Fprintf(os.Stderr, "[tart-extract] done %s: %d files, %.1f MiB\n", rp.dst, fc, float64(bc)/(1024*1024))
		}
		if err := closeFn(); err != nil {
			fmt.Fprintf(os.Stderr, "error closing tar: %v\n", err)
			os.Exit(1)
		}
		fmt.Fprintf(os.Stderr, "[tart-extract] Xcode COMPLETE: %d files, %.2f GiB uncompressed\n", totalFiles, float64(totalBytes)/(1024*1024*1024))
	}

	if *outMetalDmg != "" {
		base := "/System/Library/AssetsV2/com_apple_MobileAsset_MetalToolchain"
		dir, err := dataReader.Lookup(base)
		if err != nil || dir.Type != uint16(types.DT_DIR) {
			fmt.Fprintf(os.Stderr, "[tart-extract] no %s found\n", base)
			return
		}
		assets, _ := dataReader.ReadDirID(dir.ID)
		found := false
		for _, a := range assets {
			if !strings.HasSuffix(a.Name, ".asset") || a.Type != uint16(types.DT_DIR) {
				continue
			}
			restorePath := path.Join(base, a.Name, "AssetData/Restore")
			rdir, err := dataReader.Lookup(restorePath)
			if err != nil || rdir.Type != uint16(types.DT_DIR) {
				continue
			}
			rfiles, _ := dataReader.ReadDirID(rdir.ID)
			for _, rf := range rfiles {
				if strings.HasSuffix(rf.Name, ".dmg") && rf.Type == uint16(types.DT_REG) {
					f, err := dataReader.OpenFileID(rf.ID)
					if err != nil {
						fmt.Fprintf(os.Stderr, "error opening %s: %v\n", rf.Name, err)
						os.Exit(1)
					}
					fmt.Fprintf(os.Stderr, "[tart-extract] extracting %s/%s (%.1f MiB) -> %s...\n",
						restorePath, rf.Name, float64(f.Size)/(1024*1024), *outMetalDmg)
					out, err := os.Create(*outMetalDmg)
					if err != nil {
						fmt.Fprintf(os.Stderr, "error creating %s: %v\n", *outMetalDmg, err)
						os.Exit(1)
					}
					if _, err := io.Copy(out, io.NewSectionReader(f, 0, f.Size)); err != nil {
						out.Close()
						fmt.Fprintf(os.Stderr, "error copying metal dmg: %v\n", err)
						os.Exit(1)
					}
					if err := out.Close(); err != nil {
						fmt.Fprintf(os.Stderr, "error closing metal dmg: %v\n", err)
						os.Exit(1)
					}
					found = true
					break
				}
			}
			if found {
				break
			}
		}
		if !found {
			fmt.Fprintf(os.Stderr, "[tart-extract] warning: no MetalToolchain Restore/*.dmg found\n")
		}
	}
}
