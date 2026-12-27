# Render a Cask locally

Use Python 3.11+ with the final DMGs. The app name must match the bundle stem. Use public URLs only. Review the Ruby output before publishing.

```bash
python3 cask.py demo Demo 1.0 https://example.org --universal Demo.dmg https://example.org/Demo.dmg
python3 cask.py demo Demo 1.0 https://example.org --arm arm.dmg https://example.org/arm.dmg --intel intel.dmg https://example.org/intel.dmg
```
