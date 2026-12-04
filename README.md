# 台日機票查價與 LINE 推播

GitHub Actions 在台灣時間每天 **07:45** 查價，**19:45** 複查。GitHub 排程可能延遲，超過當次時段就跳過。早報與晚報各送一則 LINE 給兩位不同收件人。原有的 `LINE push test` 工作流程仍可單獨使用。

## 怎麼查價

- 使用 [SerpApi Google Flights API](https://serpapi.com/google-flights-api)。依 [SerpApi 公開方案說明](https://github.com/serpapi/public-roadmap/issues/2927)，免費帳戶每月有 250 次搜尋。早上最多 4 次，晚上最多 2 次，31 天合計最多 186 次，剩 64 次供額外測試使用。請使用免費方案且不要開啟付費升級。排程本身不自動重試；同日同時段的重複排程及重新執行會略過查價。
- 每早選一組日期，輪替未來 1–90 天的出發偏移與 5–10 天停留天數。每次共查桃園往返大阪關西及名古屋中部的四個單程航段。共用航段即可比較同城來回與兩種不同城進出。兩段各自訂位；不同城行程的大阪至名古屋或反向地面交通不包含在報價內。
- 查兩位成人、直飛、經濟艙、TWD。每種行程列出兩段皆為廉航及兩段皆為傳統航空的本次兩人含稅最低組合。航空類別依查價結果的航班代碼，未分類及混搭不列入。這是每次日期組合與 API 回傳結果的最低價，無法保證涵蓋 90 天內所有日期或同一張來回、多城市票。行李以 API 回傳為準，缺少資料會標示；附加費及即時售價以查價連結的票價明細為準。
- 晚上針對早上最低總價所屬行程重查去、回兩段，追蹤早報列出的確切航班。其他行程沿用並標示早報價格。缺資料、查詢失敗或原班次重新查不到時，報告會依情況標示。早報狀態暫存於 GitHub Actions artifact，內容僅有查價資料。

## GitHub Actions secrets

在儲存庫 **Settings → Secrets and variables → Actions** 保留既有的 `LINE_CHANNEL_ACCESS_TOKEN` 與 `LINE_USER_ID`。新增 `SERPAPI_API_KEY`（免費方案）和 `LINE_USER_ID_2`（第二位收件人，與第一位相異）。兩位都需要符合此 LINE 官方帳號的推播條件，例如已加好友。缺少任一必要值時，排程會在查價或推播前停止。

## 不發 LINE 的測試

執行 `python3 -B -m unittest discover -s tests -v`。GitHub Actions 裡的 **Daily flight prices and LINE → Run workflow** 也只跑離線測試，無需任何密鑰。測試使用模擬回應，不消耗票價額度或發送 LINE。
