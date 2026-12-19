# PequeRoku landing page

Nginx serves the files in `source/landing/page` directly. There is no build step.
The landing, terms and privacy pages share `styles.css` and `main.js`.

## Preview

From `source/landing`, run the following command and open http://127.0.0.1:8291/.

```sh
python3 -m http.server 8291 --bind 127.0.0.1 --directory page
```

Use `/privacy.html` and `/terms.html` in the static preview. The full stack adds
`/privacy` and `/terms`, proxies `/dashboard/` to the React app and routes API
and MCP requests. See `source/nginx/default.conf` for the full routing rules.

The default theme is dark. The switch saves an explicit choice in local storage.
Use `?theme=light` or `?theme=dark` for previews without changing the saved choice.
Use `?motion=off` to disable transitions and smooth scrolling.

## Assets

- `utils/ide.webp` is a screenshot of the React IDE in mock mode with a Node.js
  example open. Capture a new one from the app when the editor UI changes.
- `utils/features.png` contains four 24 × 24 icons in a horizontal strip.
- Manrope and the Tabler icon sprite are served locally. Their licenses are in
  `page/utils`.
- The demo uses `editor.webp` as a poster. Keep the WebM and MP4 sources in sync
  when replacing the recording. Playback starts on request.
- The GitHub link works even if the optional star count request fails.

## Checks

Run `npm ci` and `npm run ci` from `source/landing` for Biome. Run `npm run fix`
to apply safe fixes. HTML formatting is disabled in `biome.json`.

For UI changes, check the following in both themes at desktop and phone widths.

- Open and dismiss the mobile menu with the keyboard. Follow a section link.
- Play and pause the demo. Check the setup commands and all three integration
  examples, including keyboard tab selection and clipboard fallback.
- Check the terms and privacy pages and verify the header does not obscure
  anchor targets.
