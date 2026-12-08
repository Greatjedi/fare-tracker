# Brand assets

`logo.svg` is the source of truth (512x512 rounded dark tile #1f232b, includes its own
rounded corners). Do not edit it casually.

`logo-maskable.svg` is the PWA maskable variant: full-bleed square #1f232b background
(no rounded corners, no transparency) with the logo's inner artwork at 0.8 scale, centred,
so it survives circle/squircle masks.

## Regenerating the raster icons

Render with `rsvg-convert` (librsvg). Run from this directory:

```bash
cd frontend/brand
rsvg-convert -w 192 -h 192 logo.svg          -o icon-192.png
rsvg-convert -w 512 -h 512 logo.svg          -o icon-512.png
rsvg-convert -w 512 -h 512 logo-maskable.svg -o icon-maskable-512.png
rsvg-convert -w 180 -h 180 logo-maskable.svg -o apple-touch-icon.png
rsvg-convert -w 32 -h 32 logo.svg            -o favicon-32.png
```

Notes:

- `icon-192.png` / `icon-512.png` / `favicon-32.png` come from `logo.svg` as is
  (transparent outside the rounded tile — fine for favicons and manifest "any").
- `icon-maskable-512.png` and `apple-touch-icon.png` come from `logo-maskable.svg`;
  both are fully opaque (no transparency) as iOS and maskable icons require.
- If `logo.svg` artwork changes, update the inner artwork in `logo-maskable.svg`
  to match (keep the 0.8-scale centring transform).
- `og.png` / `og.jpg` / `make_og.py` are the Open Graph image pipeline; not regenerated here.