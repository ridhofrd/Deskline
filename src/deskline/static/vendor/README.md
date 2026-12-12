# Vendored files

Served by Deskline itself, so the dashboard's Content-Security-Policy can stay at
`script-src 'self'` with no outside script hosts.

| File | Source | Version | License |
|---|---|---|---|
| `twilio-voice.min.js` | `dist/twilio.min.js` from the npm package `@twilio/voice-sdk` | 2.19.1 | Apache-2.0, see `twilio-voice-LICENSE.md` |

npm tarball integrity (checked when it was copied):
`sha512-iMk+1krBUBGX4ACH6+KwOaWuci34VyhiQ5jk3Iluon/9QwSjzTb+bd5PPMKVtr5ouNMLwvY+fGutxtBXLqbPyg==`

SHA-256 of `twilio-voice.min.js`: `cfbc0d69e774cc5ab8d8be694defcbc1df7b7fca88afc24cbfaf397cdcde7e1f`

To update: download the new tarball from https://registry.npmjs.org/@twilio/voice-sdk, check
its integrity against the registry, copy `package/dist/twilio.min.js` and `package/LICENSE.md`
here, and update this table and the hashes.
