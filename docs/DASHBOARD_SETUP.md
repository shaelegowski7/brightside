# Dashboard tab: connecting the Google Sheet

The app's **Dashboard** tab (`GET /dashboard.json`, `app/business_dashboard.py`) joins two things:

- **Seller Central, live:** FBA stock counts, every listing and its errors, and the last 30 days of orders. This uses the SP-API keys already on Railway, so it works straight away.
- **The Brightside Google Sheet:** the Stock & Sales, Monthly and Expenses tabs. These give the buy list, stock value, profit, monthly cash and suppliers. The server reads the sheet as a Google **service account**, which needs setting up once (about 5 minutes).

With `dashboard.sheet_id` empty in `config.yaml` (as it has been since 3 Dec 2026), the tab shows the Seller Central sections only and makes no mention of a sheet. Once a sheet ID is set, the tab shows a yellow note until the steps below are done.

## One-off setup

1. Go to <https://console.cloud.google.com/> and sign in with the Google account that owns the sheet. Create a project, for example `brightside-dashboard`.
2. **Turn on the Google Sheets API:** go to *APIs & Services → Library*, search "Google Sheets API", then click **Enable**.
3. **Create the service account:** go to *IAM & Admin → Service accounts → Create service account*.
   - Name it `dashboard-reader`.
   - Skip the optional role and user-access steps, then click **Done**.
4. **Download its key:** open the new account, go to *Keys → Add key → Create new key*, choose **JSON**, and click **Create**. A `.json` file downloads.
5. **Share the sheet with it:**
   - Open the Brightside sheet and click **Share**.
   - Paste the service account's email (it ends in `@…iam.gserviceaccount.com` and is shown on the account page and inside the JSON as `client_email`).
   - Set it to **Viewer**, untick *Notify*, and click **Share**.
6. **Give the key to the server:** in Railway, open the brightside service, go to **Variables → New variable**, and add:
   - Name: `GOOGLE_SERVICE_ACCOUNT_JSON`
   - Value: the whole contents of the JSON file. Open it in Notepad, select all, copy, and paste.

   Railway redeploys by itself.
7. **Delete the downloaded JSON file** from your computer. It's a password-equivalent, and Railway now holds the only copy that's needed.

Then open the app, go to **Dashboard** and press **Refresh**. All four source chips should be green.

## Notes

- **Read-only.** The key only has the `spreadsheets.readonly` scope, so the dashboard can't change the sheet.
- **The sheet ID** is in `config.yaml` under `dashboard.sheet_id`. The ID on its own gives no access.
- **Columns are found by their header names** (Ref, Product, ASIN, SKU, Status, Units left…). Moving or adding columns is fine, but renaming a header the dashboard uses would hide that number.
- **Caching:** data is cached for 10 minutes. **Refresh** re-reads it, at most once a minute, because Amazon's Orders API only allows about one call a minute once its burst is used up.
- **Error messages:**
  - "The sheet isn't shared with …": step 5 was missed or used a different email.
  - "Google refused the service-account key": the variable in step 6 isn't the full JSON.
