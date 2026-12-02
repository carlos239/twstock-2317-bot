import os
import re
import io
import csv
import time
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup
import pandas as pd
from PIL import Image, ImageDraw, ImageFont

# 相容新版 Pillow 與 ddddocr
if not hasattr(Image, "ANTIALIAS"):
    Image.ANTIALIAS = Image.Resampling.LANCZOS
import ddddocr

# ================= 設定區（金鑰由 GitHub Secrets 自動注入） =================
TG_BOT_TOKEN = os.environ["TG_BOT_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]
STOCK_ID = "2317"

# 精準 4 碼外資代碼表（含 9A81 永豐匯立、8890 大和國泰，排除 9105 群益高盛）
FOREIGN_CODES = {
    "1360", "1380", "1440", "1470", "1480", "1520", "1530",
    "1560", "1570", "1590", "1650", "8440", "8890",
    "8900", "8960", "9A81"
}

# ================= 1. 自動破解驗證碼並下載證交所 BSR 資料 =================
def fetch_twse_bsr_data(stock_id: str, max_retries: int = 12) -> tuple[pd.DataFrame, str]:
    base_url = "https://bsr.twse.com.tw/bshtm/"
    menu_url = "https://bsr.twse.com.tw/bshtm/bsMenu.aspx"
    content_url = "https://bsr.twse.com.tw/bshtm/bsContent.aspx"
    csv_url = "https://bsr.twse.com.tw/bshtm/bsContent.aspx?v=t"

    base_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    }

    ocr = ddddocr.DdddOcr(show_ad=False)

    for attempt in range(1, max_retries + 1):
        try:
            session = requests.Session()
            session.headers.update(base_headers)

            # 1. 先進入入口頁建立 Cookie，再抓 bsMenu.aspx
            session.get(base_url, timeout=20)
            resp = session.get(menu_url, headers={"Referer": base_url}, timeout=20)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")

            # 只收集 hidden / text 與「已勾選的 radio/checkbox」，排除 btnReset 等按鈕
            payload = {}
            for inp in soup.find_all("input"):
                name = inp.get("name")
                if not name:
                    continue
                inp_type = (inp.get("type") or "text").lower()
                if inp_type in ("hidden", "text"):
                    payload[name] = inp.get("value", "")
                elif inp_type in ("radio", "checkbox") and inp.has_attr("checked"):
                    payload[name] = inp.get("value", "")

            raw_date = payload.get("HiddenField_spDate", "").strip()
            if len(raw_date) == 8 and raw_date.isdigit():
                trade_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
            else:
                trade_date = pd.Timestamp.now(tz="Asia/Taipei").strftime("%Y-%m-%d")

            img_tag = soup.find("img", src=lambda s: s and "captchaimage" in s.lower())
            if not img_tag:
                print(f"[第 {attempt} 次] 找不到驗證碼圖片，重試中...")
                time.sleep(1)
                continue

            captcha_url = urljoin(menu_url, img_tag["src"])
            img_resp = session.get(captcha_url, headers={"Referer": menu_url}, timeout=20)
            img_resp.raise_for_status()

            # 2. 用 ddddocr 辨識 5 碼驗證碼
            raw_code = ocr.classification(img_resp.content)
            code = re.sub(r"[^A-Za-z0-9]", "", raw_code).upper()
            if len(code) != 5:
                print(f"[第 {attempt} 次] 辨識長度不符 ({code})，直接重試...")
                continue

            # 3. 送出查詢表單（僅帶入 btnOK）
            payload["TextBox_Stkno"] = stock_id
            payload["CaptchaControl1"] = code
            payload["btnOK"] = "查詢"

            post_headers = {
                "Referer": menu_url,
                "Origin": "https://bsr.twse.com.tw",
                "Content-Type": "application/x-www-form-urlencoded",
            }
            post_resp = session.post(menu_url, data=payload, headers=post_headers, timeout=20)
            post_resp.raise_for_status()

            if "驗證碼錯誤" in post_resp.text:
                print(f"[第 {attempt} 次] 驗證碼猜錯 ({code})，自動重試...")
                time.sleep(1)
                continue

            if "HyperLink_DownloadCSV" not in post_resp.text:
                print(f"[第 {attempt} 次] 查詢未通過驗證 ({code})，自動重試...")
                time.sleep(1)
                continue

            print(f"🔑 [第 {attempt} 次] 驗證碼通過 ({code})！正在下載交易明細...")

            # 4A. 優先嘗試下載官方 CSV（帶完整 Referer）
            csv_resp = session.get(csv_url, headers={"Referer": menu_url}, timeout=20)
            if csv_resp.status_code == 200:
                for enc in ("utf-8-sig", "cp950", "big5"):
                    try:
                        decoded = csv_resp.content.decode(enc)
                        if "券商" in decoded and stock_id in decoded:
                            print(f"✅ 成功下載 CSV！交易日期：{trade_date}")
                            return parse_csv_text(decoded), trade_date
                    except UnicodeDecodeError:
                        continue

            # 4B. 備援路線：若 CSV 端點仍受限，直接解析 bsContent.aspx 網頁表格
            print(f"ℹ️ CSV 端點回應 {csv_resp.status_code}，切換為直接解析網頁明細表...")
            html_resp = session.get(content_url, headers={"Referer": menu_url}, timeout=20)
            html_resp.raise_for_status()
            df = parse_bsr_html(html_resp.text)
            print(f"✅ 成功從網頁解析明細！交易日期：{trade_date}")
            return df, trade_date

        except Exception as e:
            print(f"[第 {attempt} 次] 連線或解析異常：{e}")
            time.sleep(2)

    raise RuntimeError(f"連續嘗試 {max_retries} 次仍無法取得證交所 BSR 資料，請稍後再試。")

# ================= 2. 解析 CSV 或 HTML 明細與計算邏輯 =================
def parse_csv_text(csv_text: str) -> pd.DataFrame:
    rows = []
    reader = csv.reader(io.StringIO(csv_text))
    for i, r in enumerate(reader):
        if i < 3:
            continue
        if len(r) >= 5 and r[0].strip() != "":
            rows.append(r[0:5])
        if len(r) >= 11 and r[6].strip() != "":
            rows.append(r[6:11])

    if not rows:
        raise ValueError("CSV 內容為空，無法解析。")

    df = pd.DataFrame(rows, columns=["序號", "券商", "價格", "買進股數", "賣出股數"])
    return normalize_trade_df(df)

def parse_bsr_html(html_text: str) -> pd.DataFrame:
    soup = BeautifulSoup(html_text, "html.parser")
    rows = []
    for tr in soup.find_all("tr"):
        tds = [td.get_text(strip=True) for td in tr.find_all("td")]
        if len(tds) == 5 and tds[0].isdigit():
            rows.append(tds)
    if not rows:
        raise ValueError("網頁中找不到分點交易明細列。")
    df = pd.DataFrame(rows, columns=["序號", "券商", "價格", "買進股數", "賣出股數"])
    return normalize_trade_df(df)

def normalize_trade_df(df: pd.DataFrame) -> pd.DataFrame:
    for col in ("價格", "買進股數", "賣出股數"):
        df[col] = df[col].astype(str).str.replace(",", "", regex=False)
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
    df["券商"] = df["券商"].str.replace("\u3000", "", regex=False).str.replace(" ", "", regex=False).str.strip()
    df["券商代碼"] = df["券商"].str[:4]
    df["券商名稱"] = df["券商"].str[4:]
    df["買進金額"] = df["價格"] * df["買進股數"]
    df["賣出金額"] = df["價格"] * df["賣出股數"]
    return df

def calc_buy_low_sell_high_pnl(sub_df: pd.DataFrame) -> float:
    tot_b = sub_df["買進股數"].sum()
    tot_s = sub_df["賣出股數"].sum()
    dt_shares = min(tot_b, tot_s)
    if dt_shares <= 0:
        return 0.0

    rem = dt_shares
    cost_low = 0.0
    for _, r in sub_df.sort_values("價格", ascending=True).iterrows():
        if r["買進股數"] > 0:
            take = min(rem, r["買進股數"])
            cost_low += take * r["價格"]
            rem -= take
            if rem <= 0:
                break

    rem = dt_shares
    rev_high = 0.0
    for _, r in sub_df.sort_values("價格", ascending=False).iterrows():
        if r["賣出股數"] > 0:
            take = min(rem, r["賣出股數"])
            rev_high += take * r["價格"]
            rem -= take
            if rem <= 0:
                break

    # 低買高賣法（含 0.15% 證交稅與雙邊 5 折手續費）
    return round((rev_high - cost_low - rev_high * 0.0015 - (cost_low + rev_high) * 0.001425 * 0.5) / 10000.0, 1)

def analyze_data(df: pd.DataFrame):
    grp = df.groupby(["券商代碼", "券商名稱"], as_index=False).agg(
        買進股數=("買進股數", "sum"),
        賣出股數=("賣出股數", "sum"),
        買進金額=("買進金額", "sum"),
        賣出金額=("賣出金額", "sum"),
    )

    pnl_map = {code: calc_buy_low_sell_high_pnl(sub) for code, sub in df.groupby("券商代碼")}
    grp["粗估當沖損益(萬)"] = grp["券商代碼"].map(pnl_map)
    grp["買進張數"] = (grp["買進股數"] / 1000).round(0).astype(int)
    grp["賣出張數"] = (grp["賣出股數"] / 1000).round(0).astype(int)
    grp["買超張數"] = ((grp["買進股數"] - grp["賣出股數"]) / 1000).round(0).astype(int)
    grp["均買價"] = (grp["買進金額"] / grp["買進股數"]).fillna(0).round(2)
    grp["均賣價"] = (grp["賣出金額"] / grp["賣出股數"]).fillna(0).round(2)
    grp["當沖股數"] = grp[["買進股數", "賣出股數"]].min(axis=1)
    grp["券商屬性"] = grp["券商代碼"].apply(lambda c: "外資" if c in FOREIGN_CODES else "本土")

    total_vol = int(round(df["買進股數"].sum() / 1000))
    f_all = grp[grp["券商屬性"] == "外資"]
    f_buy = int(round(f_all["買進股數"].sum() / 1000))
    f_sell = int(round(f_all["賣出股數"].sum() / 1000))
    f_net = f_buy - f_sell

    top20_buy = grp.sort_values("買超張數", ascending=False).head(20).copy()
    top20_sell = grp.sort_values("買超張數", ascending=True).head(20).copy()
    excluded = set(top20_buy["券商代碼"]).union(set(top20_sell["券商代碼"]))
    other_dt = grp[~grp["券商代碼"].isin(excluded)].sort_values("當沖股數", ascending=False).head(10).copy()

    return grp, top20_buy, top20_sell, other_dt, total_vol, f_buy, f_sell, f_net

# ================= 3. 繪製高解析度對照表圖片 =================
def load_fonts():
    reg_candidates = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
        r"C:\Windows\Fonts\msjh.ttc",
    ]
    bold_candidates = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        r"C:\Windows\Fonts\msjhbd.ttc",
        r"C:\Windows\Fonts\msjh.ttc",
    ]
    reg_path = next((p for p in reg_candidates if os.path.exists(p)), None)
    bold_path = next((p for p in bold_candidates if os.path.exists(p)), reg_path)
    return {
        "banner": ImageFont.truetype(bold_path, 22),
        "hdr": ImageFont.truetype(bold_path, 16),
        "data": ImageFont.truetype(reg_path, 16),
        "data_bold": ImageFont.truetype(bold_path, 16),
    }

def build_image(top20_buy, top20_sell, other_dt, total_vol, f_buy, f_sell, f_net, date_str) -> str:
    fonts = load_fonts()

    col_widths = [125, 95, 95, 100, 90, 90, 155]
    side_w = sum(col_widths)
    gap_w = 18
    margin = 16
    total_w = margin * 2 + side_w * 2 + gap_w

    banner_h = 46
    top_gap = 14
    hdr_h = 34
    row_h = 28
    mid_gap = 12
    sub_banner_h = 32

    total_h = margin + banner_h + top_gap + hdr_h + row_h * 20 + mid_gap + sub_banner_h + hdr_h + row_h * 5 + margin

    img = Image.new("RGB", (total_w, total_h), "#FFFFFF")
    draw = ImageDraw.Draw(img)

    NAVY_DARK, SLATE_SUB = "#1F3864", "#2F5597"
    LIGHT_BG, ZEBRA_BG, BORDER_GRAY = "#F2F5F9", "#F9FAFC", "#D9D9D9"
    RED_TEXT, RED_FILL = "#C00000", "#FCE4D6"
    GREEN_TEXT, GREEN_FILL = "#00703C", "#E2EFDA"
    GOLD_FILL, TEXT_DARK = "#FFF2CC", "#222222"

    def draw_text_aligned(box, text, font, fill, align="center", pad=8):
        x0, y0, x1, y1 = box
        bbox = draw.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        ty = y0 + (y1 - y0 - th) // 2 - bbox[1]
        if align == "center":
            tx = x0 + (x1 - x0 - tw) // 2
        elif align == "left":
            tx = x0 + pad
        else:
            tx = x1 - tw - pad
        draw.text((tx, ty), text, font=font, fill=fill)

    y = margin
    left_box = (margin, y, margin + side_w, y + banner_h)
    right_box = (margin + side_w + gap_w, y, total_w - margin, y + banner_h)

    l_text = f"外資{'買超' if f_net >= 0 else '賣超'}，買進：{f_buy:,}，賣出：{f_sell:,}，淨額：{f_net:+,}"
    draw.rectangle(left_box, fill=RED_FILL if f_net >= 0 else GREEN_FILL)
    draw_text_aligned(left_box, l_text, fonts["banner"], RED_TEXT if f_net >= 0 else GREEN_TEXT, "center")

    r_text = f"股票代碼：2317（鴻海）｜日期：{date_str}｜成交量：{total_vol:,} 張"
    draw.rectangle(right_box, fill=LIGHT_BG)
    draw_text_aligned(right_box, r_text, fonts["banner"], NAVY_DARK, "center")
    y += banner_h + top_gap

    headers = ["券商名稱", "買進張數", "賣出張數", "買超張數", "均買價", "均賣價", "粗估當沖損益(萬)"]

    def draw_header(x_start, y_top):
        cx = x_start
        for w, h in zip(col_widths, headers):
            box = (cx, y_top, cx + w, y_top + hdr_h)
            draw.rectangle(box, fill=NAVY_DARK, outline=BORDER_GRAY)
            draw_text_aligned(box, h, fonts["hdr"], "#FFFFFF", "center")
            cx += w

    def draw_row(x_start, y_top, row_vals, idx, mode="buy"):
        is_foreign = (row_vals[7] == "外資")
        bg = GOLD_FILL if is_foreign else (ZEBRA_BG if idx % 2 == 1 else "#FFFFFF")
        formatted = [
            str(row_vals[0]),
            f"{int(row_vals[1]):,}",
            f"{int(row_vals[2]):,}",
            f"{int(row_vals[3]):+,}" if int(row_vals[3]) != 0 else "0",
            f"{float(row_vals[4]):,.2f}",
            f"{float(row_vals[5]):,.2f}",
            f"{float(row_vals[6]):+,.1f}" if float(row_vals[6]) != 0 else "0.0",
        ]
        cx = x_start
        for i, (w, txt) in enumerate(zip(col_widths, formatted)):
            box = (cx, y_top, cx + w, y_top + row_h)
            draw.rectangle(box, fill=bg, outline=BORDER_GRAY)
            align = "left" if i == 0 else "right"
            font, color = fonts["data"], TEXT_DARK
            if i == 0 and is_foreign:
                font = fonts["data_bold"]
            elif i == 3:
                v = int(row_vals[3])
                font = fonts["data_bold"]
                if mode == "buy":
                    color = RED_TEXT
                elif mode == "sell":
                    color = GREEN_TEXT
                else:
                    color = RED_TEXT if v > 0 else (GREEN_TEXT if v < 0 else TEXT_DARK)
            elif i == 6:
                v = float(row_vals[6])
                if v > 0:
                    font, color = fonts["data_bold"], RED_TEXT
                elif v < 0:
                    font, color = fonts["data_bold"], GREEN_TEXT
            draw_text_aligned(box, txt, font, color, align)
            cx += w

    draw_header(margin, y)
    draw_header(margin + side_w + gap_w, y)
    y += hdr_h

    cols_pick = ["券商名稱", "買進張數", "賣出張數", "買超張數", "均買價", "均賣價", "粗估當沖損益(萬)", "券商屬性"]
    buy_list = top20_buy[cols_pick].values.tolist()
    sell_list = top20_sell[cols_pick].values.tolist()
    dt_list = other_dt[cols_pick].values.tolist()

    for idx in range(20):
        if idx < len(buy_list):
            draw_row(margin, y, buy_list[idx], idx, mode="buy")
        if idx < len(sell_list):
            draw_row(margin + side_w + gap_w, y, sell_list[idx], idx, mode="sell")
        y += row_h

    y += mid_gap
    sub_box = (margin, y, total_w - margin, y + sub_banner_h)
    draw.rectangle(sub_box, fill=SLATE_SUB)
    draw_text_aligned(sub_box, "其他當沖資訊（排除前 20 大買賣超後之當沖量前 10 大分點）", fonts["hdr"], "#FFFFFF", "center")
    y += sub_banner_h

    draw_header(margin, y)
    draw_header(margin + side_w + gap_w, y)
    y += hdr_h

    for idx in range(5):
        if idx < len(dt_list):
            draw_row(margin, y, dt_list[idx], idx, mode="dt")
        if idx + 5 < len(dt_list):
            draw_row(margin + side_w + gap_w, y, dt_list[idx + 5], idx, mode="dt")
        y += row_h

    img_filename = f"鴻海2317_分點籌碼_{date_str}.png"
    img.save(img_filename, "PNG")
    return img_filename

# ================= 4. 傳送圖片到 Telegram =================
def send_telegram_photo(image_path: str, caption: str):
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendPhoto"
    with open(image_path, "rb") as f:
        res = requests.post(url, data={"chat_id": TG_CHAT_ID, "caption": caption}, files={"photo": f}, timeout=30)
    res.raise_for_status()
    print("✅ 報表圖片已成功傳送到 Telegram！")

if __name__ == "__main__":
    df, trade_date = fetch_twse_bsr_data(STOCK_ID)
    grp, top20_buy, top20_sell, other_dt, total_vol, f_buy, f_sell, f_net = analyze_data(df)
    img_file = build_image(top20_buy, top20_sell, other_dt, total_vol, f_buy, f_sell, f_net, trade_date)

    top3_b = "、".join(f"{r['券商名稱']}({r['買超張數']:+d})" for _, r in top20_buy.head(3).iterrows())
    top3_s = "、".join(f"{r['券商名稱']}({r['買超張數']:+d})" for _, r in top20_sell.head(3).iterrows())
    caption = (
        f"📊 鴻海 (2317) {trade_date} 籌碼報表\n"
        f"成交量：{total_vol:,} 張｜外資淨額：{f_net:+,} 張\n"
        f"🔴 買超前三：{top3_b}\n"
        f"🟢 賣超前三：{top3_s}"
    )
    send_telegram_photo(img_file, caption)
