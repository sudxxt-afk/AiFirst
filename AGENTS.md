# Project rules

- Python standard library only. The service must start with one command and no installs.
- Never log or commit the WB token, `.env`, real `stocks.csv`, state or logs.
- Stocks are updated by `chrtId`, not by barcode. Barcode -> chrtId mapping comes
  from `POST /content/v2/get/cards/list` (`sizes[].skus` -> `sizes[].chrtID`).
- One size can have several barcodes lying together in the warehouse: sum amounts
  per `chrtId`.
- Only the warehouse from settings is touched, resolved by exact name
  (`WB_WAREHOUSE_NAME`, default "Основной склад") or `WB_WAREHOUSE_ID`.
- Send stocks in batches of at most 1000 and only changed values after the first
  full pass. Respect 429 with backoff; never retry forever.
- A missing or empty CSV must not zero all stocks unless
  `ZERO_ON_MISSING_FILE=true` is set explicitly.
- Invalid CSV rows and unknown barcodes are skipped and reported, never guessed.
- Every behaviour change needs a test. Run: `python3 -m unittest discover -s tests`.
- Update README in the same change when commands, settings or behaviour change.
