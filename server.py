import csv
import http.server
import io
import json
import os
import random
import re
import socketserver
import threading
import time
from urllib.parse import parse_qs, urlparse
from curl_cffi import requests

VERSION = "v4.21"
FG_CACHE_VER = "v4.11"
PORT = int(os.environ.get("PORT", 8000))
CACHE_FILE = "player_extra_cache.json"
CF_PROFILE_DIR = os.path.join("cache", "fg_chrome_profile")
CACHE_TTL = 60 * 60 * 24  # 一般快取有效期：24 小時
FG_CACHE_TTL = 60 * 60 * 24 * 7  # FanGraphs 球探/合約快取有效期：7 天

cache_lock = threading.Lock()
fg_browser_lock = threading.Lock()
extra_cache = {}

if os.path.exists(CACHE_FILE):
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            loaded = json.load(f)
            if isinstance(loaded, dict):
                extra_cache = loaded
        print(f"[{VERSION} 系統初始化] 已載入現有快取 ({len(extra_cache)} 筆)")
    except Exception as e:
        print(f"[{VERSION} 系統警告] 快取載入失敗，將重新建立：{e}")
        extra_cache = {}

# Baseball Savant 官方球種名稱與代表色
PITCH_META = {
    "FF": {"name": "4-Seam", "color": "#D22D49", "dark_text": False},
    "SI": {"name": "Sinker", "color": "#FE9D00", "dark_text": True},
    "FC": {"name": "Cutter", "color": "#933F2C", "dark_text": False},
    "SL": {"name": "Slider", "color": "#EEE716", "dark_text": True},
    "ST": {"name": "Sweeper", "color": "#DDB33A", "dark_text": True},
    "CU": {"name": "Curve", "color": "#00D1ED", "dark_text": True},
    "KC": {"name": "Knuckle Curve", "color": "#6236CD", "dark_text": False},
    "SV": {"name": "Slurve", "color": "#93AFD4", "dark_text": True},
    "CH": {"name": "Change", "color": "#1DBE3A", "dark_text": False},
    "FS": {"name": "Splitter", "color": "#3BACAC", "dark_text": False},
    "FO": {"name": "Forkball", "color": "#55CCAB", "dark_text": True},
    "KN": {"name": "Knuckle", "color": "#3C5488", "dark_text": False},
    "SC": {"name": "Screwball", "color": "#60DB33", "dark_text": True},
    "CS": {"name": "Slow Curve", "color": "#0068FF", "dark_text": False},
    "EP": {"name": "Eephus", "color": "#888888", "dark_text": False},
}

FALLBACK_LG_AVG_MPH = {
    "R": {"FF": 95.3, "SI": 94.6, "FC": 90.3, "SL": 87.0, "ST": 82.8, "CU": 81.1, "KC": 82.0, "SV": 83.0, "CH": 86.8, "FS": 87.2, "FO": 86.0, "KN": 75.0},
    "L": {"FF": 93.5, "SI": 93.4, "FC": 89.0, "SL": 85.1, "ST": 81.5, "CU": 79.5, "KC": 80.5, "SV": 81.5, "CH": 84.7, "FS": 85.5, "FO": 84.5, "KN": 74.0},
}


def cache_get(key: str, ttl: int = CACHE_TTL):
    with cache_lock:
        entry = extra_cache.get(key)
        if not isinstance(entry, dict) or "ts" not in entry or "data" not in entry:
            return None, False
        if (time.time() - entry["ts"]) > ttl:
            return None, False
        return entry["data"], True


def find_fallback_fg_cache(clean_id: str, player_name: str = ""):
    """當 FanGraphs 遇 403/5xx 或快取過期時，從既有快取（含 v4.7/v4.8 舊格式）救回該球員的合約與球探報告"""
    pname_l = (player_name or "").strip().lower()
    best_data = None
    best_score = -1
    with cache_lock:
        for k, entry in extra_cache.items():
            if not k.startswith("fg_v"):
                continue
            # 格式: fg_v4.x_{id}_{name}_{year}_{role}
            parts = k.split("_")
            if len(parts) < 4:
                continue
            k_id = parts[2]
            k_name = parts[3].strip().lower()
            if not ((clean_id and clean_id not in ("0", "-1") and k_id == clean_id) or (pname_l and k_name == pname_l)):
                continue
            data = entry.get("data") if (isinstance(entry, dict) and "ts" in entry and "data" in entry) else entry
            if not isinstance(data, dict):
                continue
            has_roster = bool(data.get("roster_info"))
            has_scout = bool(data.get("scouting"))
            if not has_roster and not has_scout:
                continue
            ts = entry.get("ts", 0) if isinstance(entry, dict) else 0
            score = (10 if has_roster else 0) + (5 if has_scout else 0) + (ts / 1e12)
            if score > best_score:
                best_score = score
                best_data = data
    return best_data


def _pass_cloudflare_turnstile(page, timeout_sec: int = 35) -> bool:
    """自動偵測並模擬人類滑鼠點擊 Cloudflare Turnstile 驗證框"""
    last_click_sec = -10
    for sec in range(timeout_sec):
        title = (page.title() or "").lower()
        if "fangraphs" in title:
            page.wait_for_timeout(1000)
            return True

        if sec >= 2 and (sec - last_click_sec) >= 4:
            clicked = False
            for sel in (
                'iframe[src*="challenges.cloudflare.com"]',
                'iframe[src*="turnstile"]',
                'div.cf-turnstile',
                '#turnstile-wrapper',
            ):
                try:
                    loc = page.locator(sel).first
                    if loc.count() > 0:
                        box = loc.bounding_box()
                        if box and box["width"] > 20 and box["height"] > 20:
                            tx = box["x"] + min(32.0, box["width"] * 0.15) + random.uniform(-3.0, 3.0)
                            ty = box["y"] + (box["height"] / 2.0) + random.uniform(-3.0, 3.0)
                            page.mouse.move(tx, ty, steps=random.randint(8, 15))
                            page.wait_for_timeout(random.randint(120, 280))
                            page.mouse.click(tx, ty)
                            last_click_sec = sec
                            clicked = True
                            print(f"[{VERSION} Patchright] 已自動點擊 Cloudflare 驗證框，等待放行...")
                            break
                except Exception:
                    continue

            if not clicked:
                for fr in page.frames:
                    if "challenges.cloudflare.com" in (fr.url or ""):
                        try:
                            el = fr.frame_element()
                            box = el.bounding_box()
                            if box and box["width"] > 20 and box["height"] > 20:
                                tx = box["x"] + min(32.0, box["width"] * 0.15) + random.uniform(-3.0, 3.0)
                                ty = box["y"] + (box["height"] / 2.0) + random.uniform(-3.0, 3.0)
                                page.mouse.move(tx, ty, steps=random.randint(8, 15))
                                page.wait_for_timeout(random.randint(120, 280))
                                page.mouse.click(tx, ty)
                                last_click_sec = sec
                                print(f"[{VERSION} Patchright] 已透過 Frame 定位自動點擊 Cloudflare 驗證框...")
                                break
                        except Exception:
                            continue

        page.wait_for_timeout(1000)

    return "fangraphs" in (page.title() or "").lower()


def _fetch_fg_html_via_patchright(url: str):
    """當 curl_cffi 遭遇 Cloudflare 403 時，透過持久化 Patchright 瀏覽器（共用 Cookie + 自動點擊驗證框）抓取 FanGraphs 球員頁面"""
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        return None, None

    os.makedirs(CF_PROFILE_DIR, exist_ok=True)
    with fg_browser_lock:
        with sync_playwright() as p:
            try:
                context = p.chromium.launch_persistent_context(
                    CF_PROFILE_DIR,
                    channel="chrome",
                    headless=False,
                    no_viewport=True,
                )
            except Exception:
                context = p.chromium.launch_persistent_context(
                    CF_PROFILE_DIR,
                    headless=False,
                    no_viewport=True,
                )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                _pass_cloudflare_turnstile(page, timeout_sec=35)
                final_url = page.url
                html_text = page.content()
                if "__NEXT_DATA__" in html_text:
                    return html_text, final_url
            except Exception as e:
                print(f"[{VERSION} Patchright 抓頁異常] {url}: {e}")
            finally:
                context.close()
    return None, None


def cache_set(key: str, value):
    with cache_lock:
        extra_cache[key] = {"ts": time.time(), "data": value}
        try:
            tmp_file = f"{CACHE_FILE}.tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(extra_cache, f, ensure_ascii=False)
            os.replace(tmp_file, CACHE_FILE)
        except Exception as e:
            print(f"[{VERSION} 快取寫入警告] {e}")


def norm_key(k: str) -> str:
    return re.sub(r"[\s_\-]+", "", str(k).lower())


def pick_first(d: dict, keys: list):
    for k in keys:
        val = d.get(k)
        if val is not None and str(val).strip() not in ("", "None", "null", "N/A", "-"):
            return str(val).strip()
    norm_map = {norm_key(k): v for k, v in d.items()}
    for k in keys:
        val = norm_map.get(norm_key(k))
        if val is not None and str(val).strip() not in ("", "None", "null", "N/A", "-"):
            return str(val).strip()
    return None


def is_valid_val(v):
    return v is not None and str(v).strip() not in ("", "None", "null", "N/A")


def _safe_float(v):
    if not is_valid_val(v):
        return None
    try:
        return float(str(v).replace("%", "").replace("$", "").replace(",", "").strip())
    except Exception:
        return None


def _fmt_money_clean(amount) -> str:
    v = _safe_float(amount)
    if v is None or v <= 0:
        return ""
    if v >= 1_000_000:
        m = v / 1_000_000
        if abs(m - round(m)) < 0.05:
            return f"${int(round(m))}M"
        return f"${m:.2f}".rstrip("0").rstrip(".") + "M"
    if v >= 1_000:
        return f"${int(round(v / 1_000))}K"
    return f"${int(round(v))}"


def extract_fg_roster_info(page_props: dict, html_text: str) -> dict:
    """從 FanGraphs __NEXT_DATA__ 與頁面文字解析 RosterResource 合約、逐年薪資、AAV、選擇權、條款備註與 MiLB Options"""
    info = {
        "contract": None,
        "status": None,
        "aav": None,
        "options": None,
        "fa_year": None,
        "service_time": None,
        "notes": [],
        "yearly": [],
    }
    yearly_map = {}

    def add_note(text):
        if isinstance(text, str):
            clean = text.strip()
            if clean and clean not in info["notes"]:
                info["notes"].append(clean)

    def parse_year_row(row: dict):
        if not isinstance(row, dict):
            return
        yr_raw = row.get("Season") or row.get("season") or row.get("Year") or row.get("year")
        if yr_raw is None:
            return
        yr_str = str(yr_raw).strip()
        if not re.match(r"^20\d{2}$", yr_str):
            return

        sal_keys = ("TotalSalary", "totalSalary", "Payroll", "payroll", "Cash", "cash", "Salary", "salary", "BaseSalary", "baseSalary", "CBT", "cbt", "AAV", "aav")
        opt_keys = ("OptionType", "optionType", "Type", "type", "ContractType", "contractType", "Status", "status", "PayrollType", "payrollType")
        has_sal = any(row.get(k) is not None for k in sal_keys)
        has_opt = any(isinstance(row.get(k), str) and any(w in row.get(k).lower() for w in ("opt", "club", "player", "mutual", "vest", "arb", "free", "fa", "guar", "signed")) for k in opt_keys)
        if not has_sal and not has_opt:
            return

        sal_val = None
        for k in ("TotalSalary", "totalSalary", "Payroll", "payroll", "Cash", "cash", "Salary", "salary", "BaseSalary", "baseSalary"):
            fv = _safe_float(row.get(k))
            if fv is not None and fv > 0:
                sal_val = fv
                break

        row_bonus = _safe_float(row.get("SigningBonus") or row.get("signingBonus") or row.get("Bonus") or row.get("bonus"))
        if row_bonus and row_bonus > 0:
            base_only = _safe_float(row.get("BaseSalary") or row.get("baseSalary"))
            if sal_val is not None and base_only is not None and abs(sal_val - base_only) < 1:
                sal_val += row_bonus

        cbt_val = None
        for k in ("CBT", "cbt", "AAV", "aav", "LuxuryTax", "luxuryTax"):
            fv = _safe_float(row.get(k))
            if fv is not None and fv > 0:
                cbt_val = fv
                break

        buyout_val = None
        for k in ("Buyout", "buyout", "OptionBuyout", "optionBuyout", "PotentialBuyout", "potentialBuyout"):
            fv = _safe_float(row.get(k))
            if fv is not None and fv > 0:
                buyout_val = fv
                break

        tag = None
        for k in ("OptionType", "optionType", "Type", "type", "Status", "status", "PayrollType", "payrollType"):
            val = row.get(k)
            if isinstance(val, str) and val.strip():
                vl = val.strip().lower()
                if "club" in vl:
                    tag = "Club Option"
                elif "player" in vl:
                    tag = "Player Option"
                elif "mutual" in vl:
                    tag = "Mutual Option"
                elif "vest" in vl:
                    tag = "Vesting Option"
                elif "pre-arb" in vl or "prearb" in vl:
                    tag = "Pre-Arb"
                elif "arb" in vl:
                    tag = val.strip() if len(val.strip()) <= 12 else "Arbitration"
                elif "free" in vl or vl == "fa":
                    tag = "Free Agent"
                if tag:
                    break

        opt_out = False
        for k in ("OptOut", "optOut", "hasOptOut", "HasOptOut"):
            v = row.get(k)
            if v in (True, 1, "1", "true", "True", "Yes", "yes"):
                opt_out = True
                break

        note_str = None
        for k in ("Notes", "notes", "Note", "note", "OptionNotes", "optionNotes"):
            v = row.get(k)
            if isinstance(v, str) and v.strip():
                note_str = v.strip()
                if "opt-out" in note_str.lower() or "opt out" in note_str.lower():
                    opt_out = True
                break

        existing = yearly_map.get(yr_str)
        new_entry = {
            "year": yr_str,
            "salary": _fmt_money_clean(sal_val) if sal_val else "-",
            "salary_raw": int(round(sal_val)) if sal_val else None,
            "aav": _fmt_money_clean(cbt_val) if cbt_val else None,
            "tag": tag,
            "buyout": _fmt_money_clean(buyout_val) if buyout_val else None,
            "opt_out": opt_out,
            "note": note_str,
        }
        if not existing or (new_entry["salary_raw"] and not existing.get("salary_raw")) or (new_entry["tag"] and not existing.get("tag")):
            yearly_map[yr_str] = new_entry

    def walk(obj):
        if isinstance(obj, dict):
            if info["contract"] is None and "YearsTotal" in obj and "ContractTotal" in obj:
                yrs = obj.get("YearsTotal")
                tot = obj.get("ContractTotal")
                s_yr = obj.get("startSeason")
                e_yr_base = obj.get("endSeason")
                e_yr_all = obj.get("endSeasonAll")
                e_yr = e_yr_base or e_yr_all
                if yrs is not None and s_yr is not None:
                    try:
                        yrs_i = int(yrs)
                        s_i = int(s_yr)
                        if e_yr_base is not None and (int(e_yr_base) - s_i + 1) == yrs_i:
                            e_yr = e_yr_base
                        elif e_yr_all is not None and (int(e_yr_all) - s_i + 1) == yrs_i:
                            e_yr = e_yr_all
                    except Exception:
                        pass

                if yrs is not None and tot is not None:
                    yr_str = f"{int(yrs)} yr" if int(yrs) == 1 else f"{int(yrs)} yrs"
                    money_str = _fmt_money_clean(tot)
                    if s_yr and e_yr:
                        span = f"({s_yr})" if str(s_yr) == str(e_yr) else f"({s_yr}-{str(e_yr)[-2:]})"
                    else:
                        span = ""
                    info["contract"] = f"{yr_str}, {money_str} {span}".strip()

                ctype = obj.get("ContractType")
                if info["status"] is None and isinstance(ctype, str) and ctype.strip():
                    info["status"] = ctype.strip()

                aav_v = _safe_float(obj.get("AAV"))
                if aav_v is None and yrs and tot:
                    try:
                        aav_v = float(tot) / float(yrs)
                    except Exception:
                        aav_v = None
                if info["aav"] is None and aav_v and aav_v > 0:
                    info["aav"] = _fmt_money_clean(aav_v)

                st_mls = obj.get("servicetime")
                if info["service_time"] is None and isinstance(st_mls, str) and st_mls.strip():
                    info["service_time"] = st_mls.strip()

                sb_tot = _safe_float(obj.get("SigningBonus"))
                if sb_tot and sb_tot > 0:
                    add_note(f"Signing Bonus: {_fmt_money_clean(sb_tot)}")

                add_note(obj.get("LongContractSummaryPayrollNote"))
                if not info["notes"]:
                    add_note(obj.get("ContractSummaryPayrollNote"))
                add_note(obj.get("NoTradeNotes"))

            if info["contract"] is None:
                for k in ("ContractSummary", "contractSummary", "ContractText"):
                    val = obj.get(k)
                    if isinstance(val, str) and ("$" in val or "yr" in val.lower()) and "{" not in val:
                        info["contract"] = re.sub(r"\s*\(RR\)\s*", "", val).strip()
                        break

            if info["options"] is None:
                for k in ("OptionYears", "optionYears", "MiLBOptions", "milbOptions", "OptionsRemaining", "optionsRemaining"):
                    val = obj.get(k)
                    if isinstance(val, (int, str)) and re.match(r"^\d+$", str(val).strip()):
                        info["options"] = int(val)
                        break

            if info["fa_year"] is None:
                for k in ("FreeAgent", "freeAgent", "FAYear", "faYear"):
                    val = obj.get(k)
                    if isinstance(val, (int, str)) and re.match(r"^20\d{2}$", str(val).strip()):
                        info["fa_year"] = str(val).strip()
                        break

            parse_year_row(obj)

            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    if isinstance(page_props, dict):
        walk(page_props)

    if html_text:
        plain = re.sub(r"<[^>]+>", " ", html_text)
        plain = re.sub(r"\s+", " ", plain)

        if info["contract"] is None:
            m_con = re.search(r"Contract\s+([0-9]+\s*yr[s]?,\s*\$[0-9.,]+[MK]?(?:\s*\([0-9\-]+\))?)", plain, re.I)
            if m_con:
                info["contract"] = m_con.group(1).strip()

        if info["aav"] is None:
            m_aav = re.search(r"AAV:\s*(\$[0-9.,]+[MK]?)", plain, re.I)
            if m_aav:
                info["aav"] = m_aav.group(1).strip()

        if info["status"] is None:
            m_rr = re.search(r"RosterResource.{0,800}", plain)
            scope = m_rr.group(0) if m_rr else plain
            if re.search(r"Pre-Arbitration", scope, re.I):
                info["status"] = "Pre-Arbitration"
            elif re.search(r"\bArbitration\b", scope, re.I):
                info["status"] = "Arbitration"

        if info["options"] is None:
            m_opt = re.search(r"MiLB Options\s+(?:Free Agent\s+)?(?:Arb Eligible\s+)?(?:\d+\.\d{3}\s+)?(\d+)", plain, re.I)
            if not m_opt:
                m_opt = re.search(r"MiLB Options.{0,40}?(\d+)", plain, re.I)
            if m_opt:
                val = int(m_opt.group(1))
                if 0 <= val <= 4:
                    info["options"] = val

    if yearly_map:
        info["yearly"] = sorted(yearly_map.values(), key=lambda x: int(x["year"]))
        if info["aav"]:
            for y in info["yearly"]:
                if not y.get("aav") and y.get("salary_raw"):
                    y["aav"] = info["aav"]

        fa_row = next((y for y in info["yearly"] if y.get("tag") == "Free Agent"), None)
        if fa_row:
            info["fa_year"] = fa_row["year"]
        else:
            arb3_row = next((y for y in reversed(info["yearly"]) if (y.get("tag") or "").upper() == "ARB 3"), None)
            if arb3_row:
                info["fa_year"] = str(int(arb3_row["year"]) + 1)
            elif info["fa_year"] is None and info["yearly"]:
                last_yr = info["yearly"][-1]
                if not (last_yr.get("tag") or "").lower().startswith(("pre-arb", "arb")):
                    info["fa_year"] = str(int(last_yr["year"]) + 1)

    has_any = any(v for k, v in info.items() if k not in ("notes", "yearly")) or bool(info["yearly"]) or bool(info["notes"])
    return info if has_any else None


def get_fg_leaderboard_data():
    cache_key = f"fg_lb_full_{FG_CACHE_VER}"
    cached, hit = cache_get(cache_key)
    if hit:
        return cached

    name_to_id = {}
    stats_map = {}

    for yr in ("2026", "2025", "2024"):
        stats_map[yr] = {"batter": {}, "pitcher": {}}
        for st, role in (("bat", "batter"), ("pit", "pitcher")):
            url = (
                f"https://www.fangraphs.com/api/leaders/major-league/data"
                f"?pos=all&stats={st}&lg=all&qual=0&type=8&season={yr}&season1={yr}"
                f"&ind=0&team=0&pageitems=2000&pagenum=1"
            )
            try:
                res = requests.get(
                    url,
                    impersonate="chrome",
                    headers={"Referer": "https://www.fangraphs.com/leaders/major-league"},
                    timeout=15,
                )
                if res.status_code != 200:
                    continue
                rows = res.json().get("data", [])
                for r in rows:
                    pname = str(r.get("PlayerName") or "").strip().lower()
                    pid = str(r.get("playerid") or "").strip()
                    if not pname:
                        continue
                    if pid and pname not in name_to_id:
                        name_to_id[pname] = pid

                    entry = {}
                    war_v = _safe_float(r.get("WAR"))
                    if war_v is not None:
                        entry["fWAR"] = round(war_v, 1)

                    if role == "batter":
                        wrc = _safe_float(r.get("wRC+"))
                        if wrc is not None:
                            entry["wRC+"] = int(round(wrc))
                        for k_src, k_dst, digits in (
                            ("wOBA", "wOBA", 3),
                            ("ISO", "ISO", 3),
                            ("BABIP", "BABIP", 3),
                            ("BsR", "BsR", 1),
                            ("Def", "Def", 1),
                        ):
                            fv = _safe_float(r.get(k_src))
                            if fv is not None:
                                entry[k_dst] = round(fv, digits)
                    else:
                        for k_src, k_dst, digits in (
                            ("FIP", "FIP", 2),
                            ("xFIP", "xFIP", 2),
                            ("SIERA", "SIERA", 2),
                            ("HR/9", "HR/9", 2),
                        ):
                            fv = _safe_float(r.get(k_src))
                            if fv is not None:
                                entry[k_dst] = round(fv, digits)
                        lob = _safe_float(r.get("LOB%"))
                        if lob is not None:
                            pct = lob * 100.0 if lob <= 1.5 else lob
                            entry["LOB%"] = f"{pct:.1f}%"
                        stuff = _safe_float(r.get("sp_stuff") or r.get("Stuff+"))
                        if stuff is not None:
                            entry["Stuff+"] = int(round(stuff))

                    if entry:
                        stats_map[yr][role][pname] = entry
            except Exception as e:
                print(f"[{VERSION} FG 排行榜抓取異常] {yr} {st}: {e}")

    print(f"[{VERSION} FG 排行榜建立完成] 共收錄 {len(name_to_id)} 位大聯盟球員正式 ID 與進階數據")
    bundle = {"name_to_id": name_to_id, "stats": stats_map}
    cache_set(cache_key, bundle)
    return bundle


def resolve_fg_url_by_name(player_name: str):
    if not player_name:
        return None
    bundle = get_fg_leaderboard_data()
    pid = bundle["name_to_id"].get(player_name.strip().lower())
    if pid:
        slug = re.sub(r"[^a-z0-9]+", "-", player_name.strip().lower()).strip("-")
        return f"https://www.fangraphs.com/players/{slug}/{pid}/stats"
    return None


def lookup_fg_live_stats(player_name: str, year: str, role: str):
    if not player_name:
        return None
    bundle = get_fg_leaderboard_data()
    return bundle["stats"].get(str(year), {}).get(role, {}).get(player_name.strip().lower())


def fetch_fg_player_scouting(fg_id: str, player_name: str = "", year: str = "2026", role: str = "batter"):
    clean_id = str(fg_id).replace(".0", "").strip()
    cache_key = f"fg_{FG_CACHE_VER}_{clean_id}_{player_name}_{year}_{role}"
    cached, hit = cache_get(cache_key, ttl=FG_CACHE_TTL)
    if hit:
        return cached

    url = f"https://www.fangraphs.com/players/-/{clean_id}/stats"
    resolved_url = url
    fg_stats = None
    roster_info = None
    html_text = ""

    try:
        res = requests.get(
            url,
            impersonate="chrome",
            headers={"Referer": "https://www.fangraphs.com/"},
            timeout=15,
        )

        if res.status_code >= 500:
            print(f"[{VERSION} FG 5xx 暫時錯誤] name={player_name} id={clean_id} status={res.status_code}，1 秒後重試...")
            time.sleep(1)
            res = requests.get(
                url,
                impersonate="chrome",
                headers={"Referer": "https://www.fangraphs.com/"},
                timeout=15,
            )

        is_blocked = res.status_code in (403, 429) or res.status_code >= 500
        is_404 = (res.status_code == 404) or (res.status_code == 200 and "Page Not Found" in res.text[:15000])
        print(f"[{VERSION} FG 查詢] name={player_name} id={clean_id} yr={year} role={role} status={res.status_code} is_404={is_404}")

        if is_blocked:
            # 1) 優先使用既有快取（含 v4.7/v4.8 舊資料），秒回合約與球探報告且免開視窗
            fb = find_fallback_fg_cache(clean_id, player_name)
            if fb:
                print(f"[{VERSION} FG 403/5xx 快取降級救援] {player_name}: 使用既有快取保留合約與球探報告")
                return fb

            # 2) 若無舊快取，嘗試以 Patchright 反偵測瀏覽器抓取
            if res.status_code in (403, 429):
                print(f"[{VERSION} FG 403] {player_name} 無既有快取，改用 Patchright 抓取...")
                pw_html, pw_url = _fetch_fg_html_via_patchright(url)
                if pw_html:
                    html_text = pw_html
                    resolved_url = pw_url or url
                else:
                    return {"scouting": None, "resolved_url": None, "fg_stats": None, "roster_info": None}
            else:
                return {"scouting": None, "resolved_url": None, "fg_stats": None, "roster_info": None}
        else:
            if is_404 and player_name:
                fg_stats = lookup_fg_live_stats(player_name, year, role)
                alt_url = resolve_fg_url_by_name(player_name)
                if alt_url:
                    print(f"[{VERSION} FanGraphs 404 自動救援成功] {player_name}: {alt_url}")
                    resolved_url = alt_url
                    res = requests.get(
                        alt_url,
                        impersonate="chrome",
                        headers={"Referer": "https://www.fangraphs.com/"},
                        timeout=15,
                    )
                    if res.status_code in (403, 429) or res.status_code >= 500:
                        fb = find_fallback_fg_cache(clean_id, player_name)
                        if fb:
                            return fb
                        return {"scouting": None, "resolved_url": resolved_url, "fg_stats": fg_stats, "roster_info": None}

            if res.status_code != 200 or ("Page Not Found" in res.text[:15000]):
                payload = {
                    "scouting": None,
                    "resolved_url": resolved_url if resolved_url != url else None,
                    "fg_stats": fg_stats,
                    "roster_info": None,
                }
                if res.status_code == 404 or ("Page Not Found" in res.text[:15000]):
                    cache_set(cache_key, payload)
                return payload

            resolved_url = res.url
            html_text = res.text

        match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html_text)
        scouting_obj = None
        page_props = {}

        if match:
            next_data = json.loads(match.group(1))
            page_props = next_data.get("props", {}).get("pageProps", {})

            def find_report(obj):
                if isinstance(obj, dict):
                    has_grade = any(k in obj for k in ["FV", "fv", "TLDR", "tldr", "Summary", "summary"])
                    has_tool = any(k in obj for k in ["Hit", "hit", "FB", "fb", "OrgRk", "orgRank", "OvrRk", "top100"])
                    if has_grade and has_tool:
                        return obj
                    for v in obj.values():
                        found = find_report(v)
                        if found:
                            return found
                elif isinstance(obj, list):
                    for item in obj:
                        found = find_report(item)
                        if found:
                            return found
                return None

            rep = find_report(page_props)
            if rep:
                tools = {}
                tool_defs = [
                    (["Hit", "hit"], "Hit"),
                    (["GamePwr", "gamePwr", "GamePower", "Game Power", "Game_Power", "Game", "game"], "Game Power"),
                    (["RawPwr", "rawPwr", "RawPower", "Raw Power", "Raw_Power", "Raw", "raw"], "Raw Power"),
                    (["Spd", "spd", "Speed", "speed", "Run"], "Speed"),
                    (["Fld", "fld", "Field", "field", "Fielding"], "Field"),
                    (["FB", "fb", "Fastball", "fastball"], "Fastball"),
                    (["SL", "sl", "Slider", "slider"], "Slider"),
                    (["CB", "cb", "Curveball", "curveball", "CU"], "Curveball"),
                    (["CH", "ch", "Changeup", "changeup"], "Changeup"),
                    (["CT", "ct", "Cutter", "cutter"], "Cutter"),
                    (["SP", "sp", "Splitter", "splitter", "FS"], "Splitter"),
                    (["CMD", "cmd", "Command", "command"], "Command"),
                ]
                for keys, label in tool_defs:
                    val = pick_first(rep, keys)
                    if val:
                        if "/" in val or (val.isdigit() and 20 <= int(val) <= 80 and int(val) % 5 == 0):
                            tools[label] = val

                scouting_obj = {
                    "report_title": pick_first(rep, ["Report", "Type", "Season", "season", "Year", "year"]) or "FanGraphs Scouting",
                    "org_rk": pick_first(rep, ["OrgRk", "orgRk", "orgRank", "Org_Rk", "org_rank", "Org Rk", "Rk_Org", "cOrgRk"]),
                    "ovr_rk": pick_first(rep, ["OvrRk", "ovrRk", "ovrRank", "Top100", "top100", "Ovr_Rk", "ovr_rank", "Ovr Rk", "Top_100", "cOvrRk"]),
                    "eta": pick_first(rep, ["ETA", "eta", "cETA", "Season", "Year"]),
                    "fv": pick_first(rep, ["FV", "fv", "cFV", "Current_FV", "FutureValue", "futureValue"]),
                    "tools": tools,
                    "tldr": pick_first(rep, ["TLDR", "tldr", "Summary", "summary", "Report", "report"]) or "無文字總結。",
                }

        roster_info = extract_fg_roster_info(page_props, html_text)
        yr_cnt = len(roster_info.get("yearly", [])) if roster_info else 0
        print(f"[{VERSION} FG RosterInfo] {player_name}: contract={roster_info.get('contract') if roster_info else None} fa={roster_info.get('fa_year') if roster_info else None} yearly_cnt={yr_cnt}")

        payload = {
            "scouting": scouting_obj,
            "resolved_url": resolved_url,
            "fg_stats": fg_stats,
            "roster_info": roster_info,
        }
        cache_set(cache_key, payload)
        return payload
    except Exception as e:
        print(f"[{VERSION} FanGraphs 球探解析異常] {fg_id}: {e}")
        return {"scouting": None, "resolved_url": None, "fg_stats": fg_stats, "roster_info": None}


def fetch_pitcher_custom_csv_row(mlbam_id: str, year: str) -> dict:
    cache_key = f"pit_csv_{year}"
    cached, hit = cache_get(cache_key)
    if not hit:
        url = "https://baseballsavant.mlb.com/leaderboard/custom"
        selections = "xera,xwoba,xba,exit_velocity_avg,barrel_batted_rate,hard_hit_percent,oz_swing_percent,whiff_percent,k_percent,bb_percent,ff_avg_speed,ff_avg_spin,groundballs_percent,release_extension"
        params = {
            "year": year, "type": "pitcher", "filter": "", "min": "1",
            "selections": selections, "chart": "false", "x": "xwoba", "y": "xwoba",
            "r": "no", "chartType": "beeswarm", "csv": "true",
        }
        row_map = {}
        try:
            res = requests.get(url, params=params, impersonate="chrome", timeout=15)
            if res.status_code == 200:
                reader = csv.DictReader(io.StringIO(res.text))
                for r in reader:
                    pid = r.get("player_id") or r.get("id")
                    if pid:
                        row_map[str(pid).strip()] = r
        except Exception:
            pass
        cache_set(cache_key, row_map)
        cached = row_map

    return (cached or {}).get(str(mlbam_id), {})


def fetch_league_pitch_avg_speed(year: str, hand: str) -> dict:
    hand = "L" if str(hand).upper() == "L" else "R"
    cache_key = f"lg_pitch_avg_{FG_CACHE_VER}_{year}_{hand}"
    cached, hit = cache_get(cache_key)
    if hit:
        return cached

    avg_map = dict(FALLBACK_LG_AVG_MPH.get(hand, {}))
    try:
        hand_url = "https://baseballsavant.mlb.com/leaderboard/pitch-arsenals"
        hand_res = requests.get(
            hand_url,
            params={"year": year, "min": "1", "type": "avg_speed", "hand": hand, "csv": "true"},
            impersonate="chrome",
            timeout=15,
        )
        hand_pids = set()
        if hand_res.status_code == 200 and "pitcher" in hand_res.text[:500].lower():
            for r in csv.DictReader(io.StringIO(hand_res.text.lstrip("\ufeff"))):
                pid = str(r.get("pitcher") or r.get("player_id") or "").strip()
                if pid:
                    hand_pids.add(pid)

        stats_cache_key = f"lg_arsenal_stats_raw_{year}"
        rows_parsed, stats_hit = cache_get(stats_cache_key)
        if not stats_hit:
            st_url = f"https://baseballsavant.mlb.com/leaderboard/pitch-arsenal-stats?type=pitcher&pitchType=&year={year}&team=&min=1&gameType=R&csv=true"
            st_res = requests.get(st_url, impersonate="chrome", timeout=20)
            rows_parsed = []
            if st_res.status_code == 200 and "pitch_type" in st_res.text[:2000]:
                for r in csv.DictReader(io.StringIO(st_res.text.lstrip("\ufeff"))):
                    pid = str(r.get("player_id") or r.get("pitcher") or "").strip()
                    pt = (r.get("pitch_type") or "").strip().upper()
                    pitches = r.get("pitches")
                    spd = r.get("avg_speed")
                    if pid and pt and is_valid_val(pitches) and is_valid_val(spd):
                        try:
                            cnt = int(float(pitches))
                            fv = float(spd)
                            if cnt > 0 and 65.0 <= fv <= 105.0:
                                rows_parsed.append((pid, pt, cnt, fv))
                        except Exception:
                            pass
            cache_set(stats_cache_key, rows_parsed)

        w_sums = {}
        w_cnts = {}
        for pid, pt, cnt, fv in (rows_parsed or []):
            if hand_pids and pid not in hand_pids:
                continue
            w_sums[pt] = w_sums.get(pt, 0.0) + fv * cnt
            w_cnts[pt] = w_cnts.get(pt, 0) + cnt

        for pt, tot_cnt in w_cnts.items():
            if tot_cnt >= 100:
                avg_map[pt] = round(w_sums[pt] / tot_cnt, 1)
    except Exception as e:
        print(f"[{VERSION} 聯盟均速抓取異常] {year} {hand}: {e}")

    cache_set(cache_key, avg_map)
    return avg_map


def _parse_ip_to_outs(ip_str) -> int:
    if not is_valid_val(ip_str):
        return 0
    parts = str(ip_str).strip().split(".")
    try:
        whole = int(parts[0])
        frac = int(parts[1]) if len(parts) > 1 else 0
        return whole * 3 + frac
    except Exception:
        return 0


def fetch_pitcher_gamelog_split(mlbam_id: str, year: str):
    """從 MLB Stats API 取得投手單季逐場登板紀錄，嚴格拆分先發 (GS > 0) 與後援 (GS == 0) 場次與出局數"""
    url = f"https://statsapi.mlb.com/api/v1/people/{mlbam_id}/stats?stats=gameLog&group=pitching&season={year}"
    try:
        res = requests.get(url, impersonate="chrome", timeout=15)
        if res.status_code != 200:
            return None
        data = res.json()
        splits = data.get("stats", [{}])[0].get("splits", []) if data.get("stats") else []
        start_games = []
        relief_games = []
        for sp in splits:
            st = sp.get("stat") or {}
            gpk = str((sp.get("game") or {}).get("gamePk") or "").strip()
            outs = _parse_ip_to_outs(st.get("inningsPitched"))
            bf_raw = st.get("battersFaced")
            bf = int(bf_raw) if is_valid_val(bf_raw) else None
            p_raw = st.get("numberOfPitches")
            if not is_valid_val(p_raw):
                p_raw = st.get("pitchesThrown")
            pitches = int(p_raw) if is_valid_val(p_raw) else None
            item = {"game_pk": gpk, "outs": outs, "bf": bf, "pitches": pitches}
            if int(st.get("gamesStarted") or 0) > 0:
                start_games.append(item)
            else:
                relief_games.append(item)
        return {"starts": start_games, "relief": relief_games}
    except Exception as e:
        print(f"[{VERSION} MLB GameLog 抓取異常] {mlbam_id} ({year}): {e}")
        return None


def _compute_start_tto_summary(start_gpks: set, game_pa_events: dict):
    """計算先發投手 1st / 2nd / 3rd+ TTO (打線輪次) 的面對打席與被 OPS"""
    if not start_gpks or not game_pa_events:
        return None

    HIT_TB = {"single": 1, "double": 2, "triple": 3, "home_run": 4}
    WALK_EVENTS = {"walk", "intent_walk", "hit_by_pitch"}
    SF_EVENTS = {"sac_fly", "sac_fly_double_play"}
    NON_AB_EVENTS = {"sac_bunt", "sac_bunt_double_play", "catcher_interf"}
    NON_PA_EVENTS = {
        "caught_stealing_2b", "caught_stealing_3b", "caught_stealing_home",
        "pickoff_1b", "pickoff_2b", "pickoff_3b", "pickoff_caught_stealing_2b",
        "pickoff_caught_stealing_3b", "pickoff_caught_stealing_home",
        "other_out", "runner_double_play", "wild_pitch", "passed_ball",
        "stolen_base_2b", "stolen_base_3b", "stolen_base_home", "balk",
        "game_advisory", "ejection", "truncated_pa",
    }

    buckets = {
        1: {"bf": 0, "ab": 0, "h": 0, "tb": 0, "bb_hbp": 0, "sf": 0},
        2: {"bf": 0, "ab": 0, "h": 0, "tb": 0, "bb_hbp": 0, "sf": 0},
        3: {"bf": 0, "ab": 0, "h": 0, "tb": 0, "bb_hbp": 0, "sf": 0},
    }

    for gpk in start_gpks:
        pa_map = game_pa_events.get(gpk)
        if not pa_map:
            continue
        batter_seen = {}
        for ab_num in sorted(pa_map.keys()):
            batter_id, ev = pa_map[ab_num]
            if not batter_id or not ev or ev in NON_PA_EVENTS:
                continue
            cnt = batter_seen.get(batter_id, 0) + 1
            batter_seen[batter_id] = cnt
            b_idx = 1 if cnt == 1 else (2 if cnt == 2 else 3)
            b = buckets[b_idx]
            b["bf"] += 1
            if ev in HIT_TB:
                b["ab"] += 1
                b["h"] += 1
                b["tb"] += HIT_TB[ev]
            elif ev in WALK_EVENTS:
                b["bb_hbp"] += 1
            elif ev in SF_EVENTS:
                b["sf"] += 1
            elif ev in NON_AB_EVENTS:
                pass
            else:
                b["ab"] += 1

    def calc_ops(b):
        obp_den = b["ab"] + b["bb_hbp"] + b["sf"]
        if obp_den <= 0 and b["ab"] <= 0:
            return None, "-"
        obp = (b["h"] + b["bb_hbp"]) / obp_den if obp_den > 0 else 0.0
        slg = b["tb"] / b["ab"] if b["ab"] > 0 else 0.0
        ops = round(obp + slg, 3)
        ops_str = f"{ops:.3f}".lstrip("0") if ops < 1.0 else f"{ops:.3f}"
        return ops, ops_str

    if buckets[1]["bf"] == 0 and buckets[2]["bf"] == 0 and buckets[3]["bf"] == 0:
        return None

    ops1, str1 = calc_ops(buckets[1])
    ops2, str2 = calc_ops(buckets[2])
    ops3, str3 = calc_ops(buckets[3])

    b12 = {k: buckets[1][k] + buckets[2][k] for k in buckets[1]}
    ops12, str12 = calc_ops(b12)
    tto3_diff = round(ops3 - ops12, 3) if (ops3 is not None and ops12 is not None and buckets[3]["bf"] >= 5) else None

    return {
        "tto1": {"bf": buckets[1]["bf"], "ops": ops1, "ops_str": str1},
        "tto2": {"bf": buckets[2]["bf"], "ops": ops2, "ops_str": str2},
        "tto3": {"bf": buckets[3]["bf"], "ops": ops3, "ops_str": str3},
        "tto12_ops": ops12,
        "tto12_ops_str": str12,
        "tto3_diff": tto3_diff,
    }


def compute_pitcher_usage_summaries(mlbam_id: str, year: str, game_innings: dict, game_start_guess: set, game_entry_diff: dict = None, game_pa_events: dict = None):
    """整合 Statcast 逐球局數與 MLB 官方 gameLog，分別計算先發 IP/GS（僅計先發局數）與後援跨局比例（僅計後援場次）"""
    gl_split = fetch_pitcher_gamelog_split(mlbam_id, year)
    start_usage = None
    relief_usage = None

    if gl_split is not None:
        start_games = gl_split["starts"]
        relief_games = gl_split["relief"]

        if start_games:
            gs = len(start_games)
            start_outs = sum(g["outs"] for g in start_games)
            start_ip_str = f"{start_outs // 3}.{start_outs % 3}"
            ip_per_gs = round((start_outs / 3.0) / gs, 2)
            six_plus_g = sum(1 for g in start_games if g["outs"] >= 18)
            six_plus_pct = round((six_plus_g / gs) * 100.0, 1)

            bf_vals = [g["bf"] for g in start_games if g.get("bf") is not None]
            bf_per_gs = round(sum(bf_vals) / len(bf_vals), 1) if bf_vals else None

            pitch_vals = [g["pitches"] for g in start_games if g.get("pitches") is not None]
            pitches_per_gs = round(sum(pitch_vals) / len(pitch_vals), 1) if pitch_vals else None

            p_bf_pairs = [(g["pitches"], g["bf"]) for g in start_games if g.get("pitches") is not None and g.get("bf")]
            tot_p_st = sum(p for p, _ in p_bf_pairs)
            tot_bf_st = sum(b for _, b in p_bf_pairs)
            pitches_per_bf = round(tot_p_st / tot_bf_st, 2) if tot_bf_st > 0 else None

            start_gpks = {g["game_pk"] for g in start_games if g.get("game_pk")}
            tto_summary = _compute_start_tto_summary(start_gpks, game_pa_events)

            start_usage = {
                "gs": gs,
                "start_ip_str": start_ip_str,
                "ip_per_gs": ip_per_gs,
                "bf_per_gs": bf_per_gs,
                "pitches_per_gs": pitches_per_gs,
                "pitches_per_bf": pitches_per_bf,
                "six_plus_g": six_plus_g,
                "six_plus_pct": six_plus_pct,
                "tto": tto_summary,
            }

        if relief_games:
            relief_g = len(relief_games)
            over_1ip_g = sum(1 for g in relief_games if g["outs"] >= 4)
            total_outs = sum(g["outs"] for g in relief_games)
            avg_ip = round((total_outs / 3.0) / relief_g, 2)
            over_1ip_pct = round((over_1ip_g / relief_g) * 100.0, 1)

            if game_innings:
                up_and_down_g = 0
                for g in relief_games:
                    inngs = game_innings.get(g["game_pk"])
                    if inngs is not None:
                        if len(inngs) >= 2:
                            up_and_down_g += 1
                    elif g["outs"] >= 4:
                        up_and_down_g += 1
                up_and_down_pct = round((up_and_down_g / relief_g) * 100.0, 1)
                exact_statcast = True
            else:
                up_and_down_g = None
                up_and_down_pct = None
                exact_statcast = False

            rel_pitch_vals = [g["pitches"] for g in relief_games if g.get("pitches") is not None]
            avg_pitches = round(sum(rel_pitch_vals) / len(rel_pitch_vals), 1) if rel_pitch_vals else None

            rel_p_bf = [(g["pitches"], g["bf"]) for g in relief_games if g.get("pitches") is not None and g.get("bf")]
            tot_p_rel = sum(p for p, _ in rel_p_bf)
            tot_bf_rel = sum(b for _, b in rel_p_bf)
            rel_pitches_per_bf = round(tot_p_rel / tot_bf_rel, 2) if tot_bf_rel > 0 else None

            tied_lead_diffs = []
            trailing_diffs = []
            close_g_cnt = 0
            entry_innings = []
            late_g_cnt = 0
            mid_inning_g_cnt = 0
            if game_entry_diff:
                for g in relief_games:
                    info = game_entry_diff.get(g["game_pk"])
                    if info is None:
                        continue
                    if isinstance(info, dict):
                        d = info.get("diff")
                        inng = info.get("inning")
                        mid_i = info.get("mid_inning")
                    else:
                        d, inng, mid_i = info, None, None
                    if d is not None:
                        if d >= 0:
                            tied_lead_diffs.append(d)
                        else:
                            trailing_diffs.append(d)
                        if abs(d) <= 2:
                            close_g_cnt += 1
                    if inng is not None:
                        entry_innings.append(inng)
                        if inng >= 7:
                            late_g_cnt += 1
                        if mid_i:
                            mid_inning_g_cnt += 1

            scored_g = len(tied_lead_diffs) + len(trailing_diffs)
            tied_lead_g = len(tied_lead_diffs) if scored_g > 0 else None
            tied_lead_pct = round((len(tied_lead_diffs) / scored_g) * 100.0, 1) if scored_g > 0 else None
            tied_lead_avg_diff = round(sum(tied_lead_diffs) / len(tied_lead_diffs), 1) if tied_lead_diffs else None
            trailing_g = len(trailing_diffs) if scored_g > 0 else None
            trailing_pct = round((len(trailing_diffs) / scored_g) * 100.0, 1) if scored_g > 0 else None
            trailing_avg_diff = round(sum(trailing_diffs) / len(trailing_diffs), 1) if trailing_diffs else None
            close_g = close_g_cnt if scored_g > 0 else None
            close_pct = round((close_g_cnt / scored_g) * 100.0, 1) if scored_g > 0 else None

            entry_g = len(entry_innings)
            late_g = late_g_cnt if entry_g > 0 else None
            late_pct = round((late_g_cnt / entry_g) * 100.0, 1) if entry_g > 0 else None
            avg_entry_inning = round(sum(entry_innings) / entry_g, 1) if entry_g > 0 else None
            mid_inning_g = mid_inning_g_cnt if entry_g > 0 else None
            mid_inning_pct = round((mid_inning_g_cnt / entry_g) * 100.0, 1) if entry_g > 0 else None

            relief_usage = {
                "relief_g": relief_g,
                "up_and_down_g": up_and_down_g,
                "up_and_down_pct": up_and_down_pct,
                "over_1ip_g": over_1ip_g,
                "over_1ip_pct": over_1ip_pct,
                "avg_ip": avg_ip,
                "avg_pitches": avg_pitches,
                "pitches_per_bf": rel_pitches_per_bf,
                "scored_g": scored_g if scored_g > 0 else None,
                "tied_lead_g": tied_lead_g,
                "tied_lead_pct": tied_lead_pct,
                "tied_lead_avg_diff": tied_lead_avg_diff,
                "trailing_g": trailing_g,
                "trailing_pct": trailing_pct,
                "trailing_avg_diff": trailing_avg_diff,
                "close_g": close_g,
                "close_pct": close_pct,
                "entry_g": entry_g if entry_g > 0 else None,
                "late_g": late_g,
                "late_pct": late_pct,
                "avg_entry_inning": avg_entry_inning,
                "mid_inning_g": mid_inning_g,
                "mid_inning_pct": mid_inning_pct,
                "exact_statcast": exact_statcast,
            }

        return start_usage, relief_usage

    # 若 MLB Stats API 暫時無法連線，退回純 Statcast 估算（排除第 1 局 0 出局先發場次）
    if game_innings:
        rel_gpks = [gpk for gpk in game_innings.keys() if gpk not in game_start_guess]
        if rel_gpks:
            relief_g = len(rel_gpks)
            up_and_down_g = sum(1 for gpk in rel_gpks if len(game_innings[gpk]) >= 2)
            relief_usage = {
                "relief_g": relief_g,
                "up_and_down_g": up_and_down_g,
                "up_and_down_pct": round((up_and_down_g / relief_g) * 100.0, 1),
                "over_1ip_g": None,
                "over_1ip_pct": None,
                "avg_ip": None,
                "exact_statcast": True,
            }

    return start_usage, relief_usage


def _compute_count_profile(count_rows: list, role: str = "pitcher"):
    """依 Statcast 逐球 (game_pk, at_bat_number, balls, strikes, events) 計算投打實戰球數優勢/中性/劣勢摘要（方案 A：2-2 歸入投手優勢、1-1/3-2 為中性，並獨立統計首球 0-0 OPS）"""
    if not count_rows:
        return None

    BAT_ADV = {(1, 0), (2, 0), (3, 0), (2, 1), (3, 1)}
    NEUTRAL_NONZERO = {(1, 1), (3, 2)}
    BAT_DISADV = {(0, 1), (0, 2), (1, 2), (2, 2)}

    HIT_TB = {"single": 1, "double": 2, "triple": 3, "home_run": 4}
    WALK_EVENTS = {"walk", "intent_walk", "hit_by_pitch"}
    SF_EVENTS = {"sac_fly", "sac_fly_double_play"}
    NON_AB_EVENTS = {"sac_bunt", "sac_bunt_double_play", "catcher_interf"}
    NON_PA_EVENTS = {
        "caught_stealing_2b", "caught_stealing_3b", "caught_stealing_home",
        "pickoff_1b", "pickoff_2b", "pickoff_3b", "pickoff_caught_stealing_2b",
        "pickoff_caught_stealing_3b", "pickoff_caught_stealing_home",
        "other_out", "runner_double_play", "wild_pitch", "passed_ball",
        "stolen_base_2b", "stolen_base_3b", "stolen_base_home", "balk",
        "game_advisory", "ejection", "truncated_pa",
    }

    is_batter = (role == "batter")
    ahead_set = BAT_ADV if is_batter else BAT_DISADV
    behind_set = BAT_DISADV if is_batter else BAT_ADV

    total_p = 0
    ahead_p = 0
    even_p = 0
    behind_p = 0
    pa_map = {}

    for gpk, ab_num, b, s, ev in count_rows:
        if b < 0 or b > 3 or s < 0 or s > 2:
            continue
        total_p += 1
        c = (b, s)
        if c in ahead_set:
            ahead_p += 1
        elif c in NEUTRAL_NONZERO:
            even_p += 1
        elif c in behind_set:
            behind_p += 1

        if gpk and ab_num is not None:
            pa_key = (gpk, ab_num)
            info = pa_map.setdefault(pa_key, {"counts": set(), "end_event": None, "end_count": None})
            info["counts"].add(c)
            if ev and ev not in NON_PA_EVENTS:
                info["end_event"] = ev
                info["end_count"] = c

    non_zero_p = ahead_p + even_p + behind_p
    if total_p <= 0 or non_zero_p <= 0:
        return None

    ahead_pct = round(ahead_p / non_zero_p * 100.0, 1)
    even_pct = round(even_p / non_zero_p * 100.0, 1)
    behind_pct = round(max(0.0, 100.0 - ahead_pct - even_pct), 1)

    completed_pas = [v for v in pa_map.values() if v["end_event"] is not None]
    pa_pool = completed_pas if completed_pas else list(pa_map.values())
    total_pa = len(pa_pool)
    if total_pa <= 0:
        return None

    ever_ahead_pa = sum(1 for v in pa_pool if v["counts"] & ahead_set)
    ever_behind_pa = sum(1 for v in pa_pool if v["counts"] & behind_set)
    two_strike_pa = sum(1 for v in pa_pool if any(s == 2 for _, s in v["counts"]))
    zero_two_pa = sum(1 for v in pa_pool if (0, 2) in v["counts"])
    two_two_pa = sum(1 for v in pa_pool if (2, 2) in v["counts"])
    three_ball_pa = sum(1 for v in pa_pool if any(b == 3 for b, _ in v["counts"]))

    def _new_bucket():
        return {"pa": 0, "ab": 0, "h": 0, "tb": 0, "bb_hbp": 0, "sf": 0}

    def _add_ev(bkt, ev):
        bkt["pa"] += 1
        if ev in HIT_TB:
            bkt["ab"] += 1
            bkt["h"] += 1
            bkt["tb"] += HIT_TB[ev]
        elif ev in WALK_EVENTS:
            bkt["bb_hbp"] += 1
        elif ev in SF_EVENTS:
            bkt["sf"] += 1
        elif ev in NON_AB_EVENTS:
            pass
        else:
            bkt["ab"] += 1

    def _calc_ops(bkt):
        obp_den = bkt["ab"] + bkt["bb_hbp"] + bkt["sf"]
        if bkt["pa"] < 3 or (obp_den <= 0 and bkt["ab"] <= 0):
            return None, "-"
        obp = (bkt["h"] + bkt["bb_hbp"]) / obp_den if obp_den > 0 else 0.0
        slg = bkt["tb"] / bkt["ab"] if bkt["ab"] > 0 else 0.0
        ops = round(obp + slg, 3)
        ops_str = f"{ops:.3f}".lstrip("0") if ops < 1.0 else f"{ops:.3f}"
        return ops, ops_str

    b_2k = _new_bucket()
    b_ahead = _new_bucket()
    b_even = _new_bucket()
    b_behind = _new_bucket()
    b_first = _new_bucket()

    for v in completed_pas:
        ev = v["end_event"]
        ec = v["end_count"]
        if not ev or not ec:
            continue
        if ec[1] == 2:
            _add_ev(b_2k, ev)
        if ec == (0, 0):
            _add_ev(b_first, ev)
        elif ec in ahead_set:
            _add_ev(b_ahead, ev)
        elif ec in behind_set:
            _add_ev(b_behind, ev)
        elif ec in NEUTRAL_NONZERO:
            _add_ev(b_even, ev)

    ops_2k, ops_2k_str = _calc_ops(b_2k)
    ops_ah, ops_ah_str = _calc_ops(b_ahead)
    ops_ev, ops_ev_str = _calc_ops(b_even)
    ops_bh, ops_bh_str = _calc_ops(b_behind)
    ops_fp, ops_fp_str = _calc_ops(b_first)
    first_pitch_end_pct = round(b_first["pa"] / len(completed_pas) * 100.0, 1) if completed_pas else 0.0

    return {
        "role": role,
        "total_pitches": total_p,
        "non_zero_pitches": non_zero_p,
        "total_pa": total_pa,
        "ahead_pct": ahead_pct,
        "even_pct": even_pct,
        "behind_pct": behind_pct,
        "ever_ahead_pct": round(ever_ahead_pa / total_pa * 100.0, 1),
        "ever_behind_pct": round(ever_behind_pa / total_pa * 100.0, 1),
        "two_strike_pct": round(two_strike_pa / total_pa * 100.0, 1),
        "zero_two_pct": round(zero_two_pa / total_pa * 100.0, 1),
        "two_two_pct": round(two_two_pa / total_pa * 100.0, 1),
        "three_ball_pct": round(three_ball_pa / total_pa * 100.0, 1),
        "first_pitch_end_pct": first_pitch_end_pct,
        "two_strike_ops": ops_2k,
        "two_strike_ops_str": ops_2k_str,
        "two_strike_end_pa": b_2k["pa"],
        "ahead_ops_str": ops_ah_str,
        "ahead_end_pa": b_ahead["pa"],
        "even_ops_str": ops_ev_str,
        "even_end_pa": b_even["pa"],
        "behind_ops_str": ops_bh_str,
        "behind_end_pa": b_behind["pa"],
        "first_pitch_ops_str": ops_fp_str,
        "first_pitch_end_pa": b_first["pa"],
    }


def fetch_batter_count_profile(mlbam_id: str, year: str):
    """抓取打者單季 Statcast 逐球紀錄並計算球數處境分析（含快取）"""
    cache_key = f"batter_counts_{VERSION}_{mlbam_id}_{year}"
    cached, hit = cache_get(cache_key)
    if hit:
        return cached

    url = (
        f"https://baseballsavant.mlb.com/statcast_search/csv"
        f"?all=true&hfGT=R%7C&hfSea={year}%7C&player_type=batter"
        f"&game_date_gt={year}-03-01&game_date_lt={year}-11-15"
        f"&batters_lookup%5B%5D={mlbam_id}&type=details"
    )

    try:
        res = requests.get(
            url,
            impersonate="chrome",
            headers={"Referer": "https://baseballsavant.mlb.com/statcast_search"},
            timeout=25,
        )
        count_rows = []
        if res.status_code == 200 and "balls" in res.text[:2000]:
            reader = csv.DictReader(io.StringIO(res.text.lstrip("﻿")))
            for r in reader:
                b_raw = r.get("balls")
                s_raw = r.get("strikes")
                if not is_valid_val(b_raw) or not is_valid_val(s_raw):
                    continue
                try:
                    b_i = int(float(b_raw))
                    s_i = int(float(s_raw))
                    gpk = str(r.get("game_pk") or "").strip()
                    ab_raw = r.get("at_bat_number")
                    ab_i = int(float(ab_raw)) if is_valid_val(ab_raw) else None
                    ev_str = (r.get("events") or "").strip().lower()
                    count_rows.append((gpk, ab_i, b_i, s_i, ev_str))
                except Exception:
                    continue

        result = _compute_count_profile(count_rows, role="batter")
        cache_set(cache_key, result)
        return result
    except Exception as e:
        print(f"[{VERSION} Batter Count Profile 抓取異常] {mlbam_id}: {e}")
        return None


def fetch_pitch_arsenal_detail(mlbam_id: str, year: str):
    cache_key = f"pitch_arsenal_{VERSION}_{mlbam_id}_{year}"
    cached, hit = cache_get(cache_key)
    if hit:
        return cached

    url = (
        f"https://baseballsavant.mlb.com/statcast_search/csv"
        f"?all=true&hfGT=R%7C&hfSea={year}%7C&player_type=pitcher"
        f"&game_date_gt={year}-03-01&game_date_lt={year}-11-15"
        f"&pitchers_lookup%5B%5D={mlbam_id}&type=details"
    )

    try:
        res = requests.get(
            url,
            impersonate="chrome",
            headers={"Referer": "https://baseballsavant.mlb.com/statcast_search"},
            timeout=25,
        )
        stats = {}
        p_throws = "R"
        total_pitches = 0
        total_lhh = 0
        total_rhh = 0
        so_deltas = []
        game_innings = {}
        game_start_guess = set()
        game_first_pitch = {}
        game_pa_events = {}
        pit_count_rows = []

        if res.status_code == 200 and "pitch_type" in res.text[:2000]:
            reader = csv.DictReader(io.StringIO(res.text.lstrip("\ufeff")))
            ignore_codes = {"", "PO", "IN", "UN", "AB", "AS", "FA"}

            for r in reader:
                gpk = str(r.get("game_pk") or "").strip()
                inng_raw = r.get("inning")
                if gpk and is_valid_val(inng_raw):
                    try:
                        inng_i = int(float(inng_raw))
                        game_innings.setdefault(gpk, set()).add(inng_i)
                        if inng_i == 1 and str(r.get("outs_when_up") or "").strip() in ("0", "0.0"):
                            game_start_guess.add(gpk)
                        ab_raw = r.get("at_bat_number")
                        pn_raw = r.get("pitch_number")
                        fld_raw = r.get("fld_score")
                        bat_raw = r.get("bat_score")
                        ab_i = int(float(ab_raw)) if is_valid_val(ab_raw) else 999
                        pn_i = int(float(pn_raw)) if is_valid_val(pn_raw) else 999
                        seq = (inng_i, ab_i, pn_i)
                        prev = game_first_pitch.get(gpk)
                        if prev is None or seq < prev[0]:
                            diff_v = (int(float(fld_raw)) - int(float(bat_raw))) if (is_valid_val(fld_raw) and is_valid_val(bat_raw)) else None
                            outs_raw = r.get("outs_when_up")
                            outs_i = int(float(outs_raw)) if is_valid_val(outs_raw) else 0
                            has_runner = any(is_valid_val(r.get(bcol)) for bcol in ("on_1b", "on_2b", "on_3b"))
                            game_first_pitch[gpk] = (seq, {
                                "diff": diff_v,
                                "inning": inng_i,
                                "mid_inning": (outs_i > 0) or has_runner,
                            })
                        ev_str = (r.get("events") or "").strip().lower()
                        bat_id = str(r.get("batter") or "").strip()
                        if ev_str and bat_id and is_valid_val(ab_raw):
                            game_pa_events.setdefault(gpk, {})[int(float(ab_raw))] = (bat_id, ev_str)
                        b_raw = r.get("balls")
                        s_raw = r.get("strikes")
                        if is_valid_val(b_raw) and is_valid_val(s_raw):
                            ab_num_i = int(float(ab_raw)) if is_valid_val(ab_raw) else None
                            pit_count_rows.append((gpk, ab_num_i, int(float(b_raw)), int(float(s_raw)), ev_str))
                    except Exception:
                        pass

                pt = (r.get("pitch_type") or "").strip().upper()
                if pt in ignore_codes:
                    continue

                if is_valid_val(r.get("p_throws")):
                    p_throws = str(r["p_throws"]).strip().upper()

                stand = (r.get("stand") or "").strip().upper()
                total_pitches += 1
                if stand == "L":
                    total_lhh += 1
                elif stand == "R":
                    total_rhh += 1

                st = stats.setdefault(pt, {
                    "code": pt,
                    "raw_name": (r.get("pitch_name") or "").strip(),
                    "count": 0,
                    "velo_sum": 0.0,
                    "velo_cnt": 0,
                    "lhh_cnt": 0,
                    "rhh_cnt": 0,
                    "lhh_delta": 0.0,
                    "rhh_delta": 0.0,
                })
                st["count"] += 1

                spd = r.get("release_speed")
                if is_valid_val(spd):
                    try:
                        st["velo_sum"] += float(spd)
                        st["velo_cnt"] += 1
                    except Exception:
                        pass

                d_raw = r.get("delta_pitcher_run_exp")
                if not is_valid_val(d_raw):
                    d_raw = r.get("delta_run_exp")
                d_val = 0.0
                if is_valid_val(d_raw):
                    try:
                        d_val = float(d_raw)
                    except Exception:
                        d_val = 0.0

                if (r.get("events") or "").strip().lower() == "strikeout" and d_val != 0.0:
                    so_deltas.append(d_val)

                if stand == "L":
                    st["lhh_cnt"] += 1
                    st["lhh_delta"] += d_val
                elif stand == "R":
                    st["rhh_cnt"] += 1
                    st["rhh_delta"] += d_val

        if total_pitches == 0 or not stats:
            fb_url = f"https://baseballsavant.mlb.com/leaderboard/pitch-arsenal-stats?type=pitcher&pitchType=&year={year}&team=&min=1&gameType=R&csv=true"
            fb_res = requests.get(fb_url, impersonate="chrome", timeout=20)
            if fb_res.status_code == 200 and "pitch_type" in fb_res.text[:2000]:
                fb_reader = csv.DictReader(io.StringIO(fb_res.text.lstrip("\ufeff")))
                for r in fb_reader:
                    pid = str(r.get("player_id") or r.get("pitcher") or "").strip()
                    if pid != str(mlbam_id):
                        continue
                    pt = (r.get("pitch_type") or "").strip().upper()
                    if not pt:
                        continue
                    cnt = int(float(r.get("pitches") or 0))
                    if cnt <= 0:
                        continue
                    total_pitches += cnt
                    spd = float(r["avg_speed"]) if is_valid_val(r.get("avg_speed")) else 0.0
                    stats[pt] = {
                        "code": pt,
                        "raw_name": (r.get("pitch_name") or pt).strip(),
                        "count": cnt,
                        "velo_sum": spd * cnt if spd > 0 else 0.0,
                        "velo_cnt": cnt if spd > 0 else 0,
                        "lhh_cnt": 0,
                        "rhh_cnt": 0,
                        "lhh_delta": 0.0,
                        "rhh_delta": 0.0,
                    }

        if total_pitches == 0 or not stats:
            cache_set(cache_key, None)
            return None

        rv_sign = -1.0
        if so_deltas and (sum(so_deltas) / len(so_deltas)) > 0:
            rv_sign = 1.0

        lg_avg_map = fetch_league_pitch_avg_speed(year, p_throws)

        def fmt_pct(cnt, tot):
            if tot <= 0 or cnt <= 0:
                return 0.0, "0%"
            pct = (cnt / tot) * 100.0
            if pct < 1.0:
                return round(pct, 1), "<1%"
            return round(pct, 1), f"{int(round(pct))}%"

        pitches_list = []
        for pt, st in sorted(stats.items(), key=lambda kv: kv[1]["count"], reverse=True):
            meta = PITCH_META.get(pt, {"name": st["raw_name"] or pt, "color": "#64748b", "dark_text": False})
            usage_num, usage_str = fmt_pct(st["count"], total_pitches)
            lhh_num, lhh_str = fmt_pct(st["lhh_cnt"], total_lhh)
            rhh_num, rhh_str = fmt_pct(st["rhh_cnt"], total_rhh)
            mph = round(st["velo_sum"] / st["velo_cnt"], 1) if st["velo_cnt"] > 0 else None

            pitches_list.append({
                "code": pt,
                "name": meta["name"],
                "color": meta["color"],
                "dark_text": meta["dark_text"],
                "count": st["count"],
                "usage": usage_num,
                "usage_str": usage_str,
                "mph": mph,
                "lg_avg_mph": lg_avg_map.get(pt),
                "lhh_usage": lhh_num,
                "lhh_usage_str": lhh_str,
                "lhh_rv": int(round(st["lhh_delta"] * rv_sign)),
                "rhh_usage": rhh_num,
                "rhh_usage_str": rhh_str,
                "rhh_rv": int(round(st["rhh_delta"] * rv_sign)),
            })

        game_entry_diff = {gpk: v[1] for gpk, v in game_first_pitch.items()}
        start_usage, relief_usage = compute_pitcher_usage_summaries(mlbam_id, year, game_innings, game_start_guess, game_entry_diff, game_pa_events)

        pit_count_profile = _compute_count_profile(pit_count_rows, role="pitcher")

        result = {
            "year": str(year),
            "p_throws": p_throws,
            "avg_label": "LHP AVG" if p_throws == "L" else "RHP AVG",
            "total_pitches": total_pitches,
            "pitches": pitches_list,
            "start_usage": start_usage,
            "relief_usage": relief_usage,
            "count_profile": pit_count_profile,
        }
        cache_set(cache_key, result)
        return result
    except Exception as e:
        print(f"[{VERSION} Pitch Arsenal 抓取異常] {mlbam_id}: {e}")
        return None


def find_metric_pair(record: dict, exact_pr: list, exact_val: list, allow_unrounded_as_pr: bool = False, fuzzy_mode: str = None):
    pr_v = None
    est_pr = None

    for k in exact_pr:
        if k.endswith("_unrounded"):
            continue
        raw_k_val = record.get(k)
        if is_valid_val(raw_k_val):
            try:
                pr_v = int(round(float(raw_k_val)))
                break
            except Exception:
                continue

    unrounded_candidates = [k for k in exact_pr if k.endswith("_unrounded")] + [
        f"{k}_unrounded" for k in exact_pr if not k.endswith("_unrounded")
    ]
    for uk in unrounded_candidates:
        u_val = record.get(uk)
        if is_valid_val(u_val):
            try:
                fv = float(u_val)
                if 0.0 <= fv <= 1.0:
                    est_pr = max(1, min(100, int(round(fv * 100))))
                else:
                    est_pr = max(1, min(100, int(round(fv))))
                break
            except Exception:
                continue

    raw_v = next((record.get(k) for k in exact_val if is_valid_val(record.get(k))), None)

    if fuzzy_mode == "extension":
        if pr_v is None and est_pr is None:
            for k, v in record.items():
                kl = k.lower()
                if "extension" in kl and kl.startswith("percent_rank_") and is_valid_val(v):
                    try:
                        fv = float(v)
                        val_int = max(1, min(100, int(round(fv * 100)))) if (kl.endswith("_unrounded") and 0.0 <= fv <= 1.0) else int(round(fv))
                        if kl.endswith("_unrounded"):
                            est_pr = val_int
                        else:
                            pr_v = val_int
                            break
                    except Exception:
                        continue
        if raw_v is None:
            for k, v in record.items():
                kl = k.lower()
                if "extension" in kl and not kl.startswith("percent_rank_") and is_valid_val(v):
                    raw_v = v
                    break
    elif pr_v is None and est_pr is None and fuzzy_mode in ("all", "fastball", "breaking", "offspeed"):
        for k, v in record.items():
            kl = k.lower()
            if not is_valid_val(v) or not kl.startswith("percent_rank_"):
                continue
            if any(bad in kl for bad in ("velo", "speed", "spin", "pitches", "count")):
                continue
            if fuzzy_mode == "all":
                if ("run_value" in kl or "swing_take" in kl) and not any(t in kl for t in ("fastball", "breaking", "offspeed")):
                    fv = float(v)
                    val_int = max(1, min(100, int(round(fv * 100)))) if (kl.endswith("_unrounded") and 0.0 <= fv <= 1.0) else int(round(fv))
                    if kl.endswith("_unrounded"):
                        est_pr = val_int
                    else:
                        pr_v = val_int
                        break
            elif fuzzy_mode in kl and ("run_value" in kl or "rv" in kl):
                fv = float(v)
                val_int = max(1, min(100, int(round(fv * 100)))) if (kl.endswith("_unrounded") and 0.0 <= fv <= 1.0) else int(round(fv))
                if kl.endswith("_unrounded"):
                    est_pr = val_int
                else:
                    pr_v = val_int
                    break

    if pr_v is None and allow_unrounded_as_pr and est_pr is not None:
        pr_v = est_pr

    return pr_v, est_pr, raw_v


def fetch_savant_official_bars(mlbam_id: str, year: str, role: str):
    cache_key = f"savant_bars_{VERSION}_{mlbam_id}_{year}_{role}"
    cached, hit = cache_get(cache_key)
    if hit:
        return cached

    url = f"https://baseballsavant.mlb.com/savant-player/{mlbam_id}"
    try:
        res = requests.get(
            url,
            impersonate="chrome",
            headers={"Referer": "https://baseballsavant.mlb.com/"},
            timeout=15,
        )
        if res.status_code != 200:
            return None

        base_final_url = res.url.split("?")[0]
        target_stats = "statcast-r-pitching-mlb" if role == "pitcher" else "statcast-r-hitting-mlb"
        if target_stats not in res.url:
            res2 = requests.get(
                f"{base_final_url}?stats={target_stats}",
                impersonate="chrome",
                headers={"Referer": "https://baseballsavant.mlb.com/"},
                timeout=15,
            )
            if res2.status_code == 200:
                res = res2

        best_record = {}
        best_score = -1
        role_matched_objs = []

        for m in re.finditer(r'\{[^{}]+\}', res.text):
            chunk = m.group(0)
            if str(year) not in chunk:
                continue
            if "percent_rank_" not in chunk and "run_value" not in chunk and "rv_" not in chunk and "xera" not in chunk and "xwoba" not in chunk:
                continue
            try:
                row = json.loads(chunk)
                if not isinstance(row, dict):
                    continue
                row_yr = str(row.get("year") or row.get("season") or "")
                if row_yr != str(year):
                    continue

                non_null_keys = " ".join(k.lower() for k, v in row.items() if is_valid_val(v))

                has_core_pit = any(
                    sig in non_null_keys
                    for sig in ["xera", "fb_velocity", "ff_avg_speed", "fb_spin", "ff_avg_spin", "extension"]
                )
                has_rv = any(sig in non_null_keys for sig in ["run_value", "rv_", "swing_take"])
                has_bat_vals = any(
                    sig in non_null_keys
                    for sig in ["bat_speed", "swing_speed", "squared_up", "outs_above_average", "arm_overall", "sprint_speed", "runs_extra_strikes", "blocks_above_average", "caught_stealing_above_average", "pop_2b_sba"]
                )

                if role == "pitcher":
                    if has_bat_vals and not has_core_pit:
                        continue
                    if not has_core_pit and not has_rv:
                        continue
                else:
                    if has_core_pit and not has_bat_vals:
                        continue
                    if not has_bat_vals and "xwoba" not in non_null_keys:
                        continue

                role_matched_objs.append(row)

                non_null_prs = sum(1 for k, v in row.items() if k.lower().startswith("percent_rank_") and is_valid_val(v))
                score = len(non_null_keys) + non_null_prs * 5 + (500 if (role == "pitcher" and has_core_pit) else 0)

                if score > best_score:
                    best_record = dict(row)
                    best_score = score
            except Exception:
                continue

        for obj in role_matched_objs:
            for k, v in obj.items():
                if not is_valid_val(best_record.get(k)) and is_valid_val(v):
                    best_record[k] = v

        if role == "pitcher":
            csv_row = fetch_pitcher_custom_csv_row(mlbam_id, year)
            if csv_row:
                for k, v in csv_row.items():
                    if is_valid_val(v) and not is_valid_val(best_record.get(k)):
                        best_record[k] = v
                if is_valid_val(csv_row.get("release_extension")):
                    best_record["release_extension"] = csv_row["release_extension"]
                elif is_valid_val(csv_row.get("extension")):
                    best_record["release_extension"] = csv_row["extension"]

        if not best_record:
            cache_set(cache_key, None)
            return None

        if role == "pitcher":
            is_pa_qualified = is_valid_val(best_record.get("percent_rank_xera"))
            has_pitch_arsenal_pr = any(
                is_valid_val(best_record.get(k))
                for k in ("percent_rank_fastball_velo", "percent_rank_fb_velocity", "percent_rank_ff_avg_speed", "percent_rank_fb_velo")
            )
        else:
            is_pa_qualified = is_valid_val(best_record.get("percent_rank_xwoba"))
            has_pitch_arsenal_pr = False

        def fmt_num(val, fmt):
            if not is_valid_val(val):
                return "-"
            fval = float(val)
            if fmt == ".3f" and abs(fval) < 1:
                return f"{fval:{fmt}}".replace("0.", ".")
            s = f"{fval:{fmt}}"
            return "0" if s == "-0" else s

        if role == "batter":
            specs = [
                ("xwOBA", ["percent_rank_xwoba"], ["xwoba"], False, ".3f", None),
                ("xBA", ["percent_rank_xba"], ["xba"], False, ".3f", None),
                ("xSLG", ["percent_rank_xslg"], ["xslg"], False, ".3f", None),
                ("Avg Exit Velo", ["percent_rank_exit_velocity_avg"], ["exit_velocity_avg"], False, ".1f", None),
                ("Barrel %", ["percent_rank_barrel_batted_rate"], ["barrel_batted_rate"], False, ".1f", None),
                ("Hard-Hit %", ["percent_rank_hard_hit_percent"], ["hard_hit_percent"], False, ".1f", None),
                ("LA Sweet-Spot %", ["percent_rank_sweet_spot_percent"], ["sweet_spot_percent"], False, ".1f", None),
                ("Bat Speed", ["percent_rank_bat_speed", "percent_rank_avg_swing_speed", "percent_rank_swing_speed"], ["avg_swing_speed", "bat_speed", "swing_speed"], True, ".1f", None),
                ("Squared-Up %", ["percent_rank_squared_up_per_swing", "percent_rank_squared_up_swing", "percent_rank_squared_up"], ["squared_up_per_swing", "squared_up_swing", "squared_up"], True, ".1f", None),
                ("Chase %", ["percent_rank_chase_percent", "percent_rank_oz_swing_percent"], ["oz_swing_percent", "chase_percent"], False, ".1f", None),
                ("Whiff %", ["percent_rank_whiff_percent"], ["whiff_percent"], False, ".1f", None),
                ("K %", ["percent_rank_k_percent"], ["k_percent"], False, ".1f", None),
                ("BB %", ["percent_rank_bb_percent"], ["bb_percent"], False, ".1f", None),
                (
                    "Range (OAA)",
                    [
                        "percent_rank_oaa",
                        "percent_rank_outs_above_average",
                        "percent_rank_oaa_unrounded",
                        "percent_rank_outs_above_average_unrounded",
                    ],
                    ["outs_above_average", "oaa"],
                    True,
                    ".0f",
                    None,
                ),
                ("Arm Strength", ["percent_rank_arm_overall"], ["arm_overall"], True, ".1f", None),
                ("Framing", ["percent_rank_catcher_framing", "percent_rank_framing", "percent_rank_runs_extra_strikes", "percent_rank_catcher_framing_unrounded"], ["runs_extra_strikes", "catcher_framing", "framing"], True, ".0f", None),
                ("Blocking", ["percent_rank_catcher_blocking", "percent_rank_blocks_above_average", "percent_rank_blocking", "percent_rank_blocks_above_average_unrounded"], ["blocks_above_average", "catcher_blocking", "blocking"], True, ".0f", None),
                ("Caught Stealing", ["percent_rank_caught_stealing_above_average", "percent_rank_cs_above_average", "percent_rank_catcher_cs", "percent_rank_caught_stealing_above_average_unrounded"], ["caught_stealing_above_average", "cs_above_average", "catcher_cs"], True, ".0f", None),
                ("Pop Time", ["percent_rank_pop_2b_sba", "percent_rank_pop_time", "percent_rank_catcher_pop_time", "percent_rank_pop_2b_sba_unrounded"], ["pop_2b_sba", "pop_time", "catcher_pop_time"], True, ".2f", None),
            ]
        else:
            specs = [
                ("Pitching Run Value", ["percent_rank_pitch_run_value", "percent_rank_swing_take_all", "percent_rank_pitching_run_value", "percent_rank_pitch_run_value_unrounded"], ["pitch_run_value", "swing_take_all", "pitching_run_value"], is_pa_qualified, ".0f", "all"),
                ("Fastball Run Value", ["percent_rank_pitch_run_value_fastball", "percent_rank_fastball_run_value", "percent_rank_pitch_run_value_fastball_unrounded"], ["pitch_run_value_fastball", "fastball_run_value"], is_pa_qualified, ".0f", "fastball"),
                ("Breaking Run Value", ["percent_rank_pitch_run_value_breaking", "percent_rank_breaking_run_value", "percent_rank_pitch_run_value_breaking_unrounded"], ["pitch_run_value_breaking", "breaking_run_value"], is_pa_qualified, ".0f", "breaking"),
                ("Offspeed Run Value", ["percent_rank_pitch_run_value_offspeed", "percent_rank_offspeed_run_value", "percent_rank_pitch_run_value_offspeed_unrounded"], ["pitch_run_value_offspeed", "offspeed_run_value"], is_pa_qualified, ".0f", "offspeed"),
                ("xERA", ["percent_rank_xera"], ["xera"], False, ".2f", None),
                ("xwOBA", ["percent_rank_xwoba"], ["xwoba"], False, ".3f", None),
                ("xBA", ["percent_rank_xba"], ["xba"], False, ".3f", None),
                ("Fastball Velo", ["percent_rank_fastball_velo", "percent_rank_fastball_avg_speed", "percent_rank_fb_velo", "percent_rank_fb_velocity", "percent_rank_ff_avg_speed"], ["fastball_velo", "fastball_avg_speed", "fb_velo", "fb_velocity", "ff_avg_speed"], True, ".1f", None),
                ("Fastball Spin", ["percent_rank_fb_spin", "percent_rank_ff_avg_spin"], ["fb_spin", "ff_avg_spin"], True, ".0f", None),
                ("Avg Exit Velo", ["percent_rank_exit_velocity_avg"], ["exit_velocity_avg"], False, ".1f", None),
                ("Chase %", ["percent_rank_chase_percent", "percent_rank_oz_swing_percent"], ["oz_swing_percent", "chase_percent"], False, ".1f", None),
                ("Whiff %", ["percent_rank_whiff_percent"], ["whiff_percent"], False, ".1f", None),
                ("K %", ["percent_rank_k_percent"], ["k_percent"], False, ".1f", None),
                ("BB %", ["percent_rank_bb_percent"], ["bb_percent"], False, ".1f", None),
                ("Barrel %", ["percent_rank_barrel_batted_rate"], ["barrel_batted_rate"], False, ".1f", None),
                ("Hard-Hit %", ["percent_rank_hard_hit_percent"], ["hard_hit_percent"], False, ".1f", None),
                ("GB %", ["percent_rank_gb_percent", "percent_rank_groundballs_percent", "percent_rank_gb", "percent_rank_groundballs_percent_unrounded"], ["gb_percent", "groundballs_percent", "gb"], is_pa_qualified, ".1f", None),
                ("Extension", ["percent_rank_release_extension", "percent_rank_extension", "percent_rank_ext", "percent_rank_release_extension_unrounded", "percent_rank_extension_unrounded", "percent_rank_ext_unrounded"], ["release_extension", "extension", "ext"], is_pa_qualified or has_pitch_arsenal_pr, ".1f", "extension"),
            ]

        bars = []
        for label, exact_pr, exact_val, allow_unrounded_pr, fmt, fuzzy_mode in specs:
            pr_v, est_pr, raw_v = find_metric_pair(
                best_record, exact_pr, exact_val, allow_unrounded_as_pr=allow_unrounded_pr, fuzzy_mode=fuzzy_mode
            )
            val_str = fmt_num(raw_v, fmt)

            if pr_v is None and val_str == "-" and not ("Run Value" in label and not is_pa_qualified):
                continue

            bars.append({
                "label": label,
                "pr": pr_v,
                "est_pr": est_pr,
                "val": val_str,
                "pa_qualified": is_pa_qualified,
            })

        result = bars if bars else None
        cache_set(cache_key, result)
        return result
    except Exception as e:
        print(f"[{VERSION} Savant 抓取異常] {mlbam_id}: {e}")
        return None


class DashboardHandler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        super().end_headers()

    def do_GET(self):
        if self.path.startswith("/api/scouting/"):
            parsed = urlparse(self.path)
            fg_id = parsed.path.split("/api/scouting/")[1].strip()
            qs = parse_qs(parsed.query)
            player_name = qs.get("name", [""])[0]
            year = qs.get("year", ["2026"])[0]
            role = qs.get("role", ["batter"])[0]
            res_obj = fetch_fg_player_scouting(fg_id, player_name, year, role) or {}
            self._send_json({
                "fg_id": fg_id,
                "scouting": res_obj.get("scouting"),
                "resolved_url": res_obj.get("resolved_url"),
                "fg_stats": res_obj.get("fg_stats"),
                "roster_info": res_obj.get("roster_info"),
            })
            return

        if self.path.startswith("/api/savant_bars/"):
            parts = self.path.split("/api/savant_bars/")[1].split("?")[0].strip().split("/")
            if len(parts) >= 3:
                mlbam_id, year, role = parts[0], parts[1], parts[2]
                bars_data = fetch_savant_official_bars(mlbam_id, year, role)
                self._send_json({"mlbam_id": mlbam_id, "year": year, "role": role, "bars": bars_data})
                return

        if self.path.startswith("/api/pitch_arsenal/"):
            parts = self.path.split("/api/pitch_arsenal/")[1].split("?")[0].strip().split("/")
            if len(parts) >= 2:
                mlbam_id, year = parts[0], parts[1]
                arsenal_data = fetch_pitch_arsenal_detail(mlbam_id, year)
                self._send_json({"mlbam_id": mlbam_id, "year": year, "arsenal": arsenal_data})
                return

        if self.path.startswith("/api/batter_counts/"):
            parts = self.path.split("/api/batter_counts/")[1].split("?")[0].strip().split("/")
            if len(parts) >= 2:
                mlbam_id, year = parts[0], parts[1]
                cp_data = fetch_batter_count_profile(mlbam_id, year)
                self._send_json({"mlbam_id": mlbam_id, "year": year, "count_profile": cp_data})
                return

        return super().do_GET()

    def _send_json(self, payload: dict):
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


class ThreadedTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    with ThreadedTCPServer(("", PORT), DashboardHandler) as httpd:
        print("==================================================")
        print(f" MLB 整合儀表板伺服器已啟動 | 版本：{VERSION}")
        print(f" 監聽埠號：{PORT}")
        print("==================================================")
        httpd.serve_forever()