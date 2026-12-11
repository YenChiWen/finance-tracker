// ---------------------------------------------------------------- 彈出視窗
const sheet = () => document.getElementById("sheet");

// 舊版 Safari（iOS 15.4 以前）不支援 <dialog>.showModal()，改用 CSS 疊在畫面上
function openSheet() {
  const d = sheet();
  if (!d || d.open) return;
  if (typeof d.showModal === "function") d.showModal();
  else {
    d.setAttribute("open", "");
    d.classList.add("sheet-fallback");
    document.body.classList.add("sheet-fallback-open");
  }
}
function closeSheet() {
  const d = sheet();
  if (d && d.open) {
    if (typeof d.close === "function") d.close();
    else d.removeAttribute("open");
    d.classList.remove("sheet-fallback");
    document.body.classList.remove("sheet-fallback-open");
  } else if (document.body.dataset.page === "sheet") {
    // 沒有彈出視窗時（整頁的記帳表單），關閉就是回上一頁
    history.length > 1 ? history.back() : (location.href = "/transactions");
  }
}

// 點背景關閉
document.addEventListener("click", (e) => {
  const d = sheet();
  if (d && e.target === d) closeSheet();
});

// 伺服器回應帶 HX-Trigger: closeSheet 時關閉
document.addEventListener("closeSheet", closeSheet);

// 視窗裡改了資料但視窗沒關（例如質押加一筆還款）：關掉視窗時刷新背後的頁面
let dataChanged = false;
document.addEventListener("dataChanged", () => (dataChanged = true));
document.addEventListener("DOMContentLoaded", () => {
  sheet()?.addEventListener("close", () => {
    if (dataChanged) location.reload();
  });
});
const _closeSheet = closeSheet;
closeSheet = function () {
  _closeSheet();
  if (dataChanged && !sheet()?.open) location.reload();
};

// 載入表單到彈出視窗後打開
document.addEventListener("htmx:afterSwap", (e) => {
  const t = e.detail.target;
  if (t.id === "sheet-content") {
    if (t.innerText.trim()) openSheet();
    else closeSheet();
  }
  setupForms(e.detail.target);
  setupFxForms(e.detail.target);
  setupStockForms(e.detail.target);
  setupAiCopy(e.detail.target);
});

// ---------------------------------------------------------------- 記帳表單
function setupForms(root) {
  root.querySelectorAll("form.tx-form").forEach((form) => {
    const sync = () => {
      const type = form.querySelector("input[name=type]:checked")?.value || "expense";
      form.querySelectorAll("[data-for-type]").forEach((el) => {
        const show = el.dataset.forType.split(" ").includes(type);
        el.classList.toggle("hidden", !show);
        el.querySelectorAll("input, select").forEach((i) => (i.disabled = !show));
      });
      // 只顯示目前選到的大類底下的小類
      const picked = form.querySelector(`[data-for-type~="${type}"] input[name=category_id]:checked`);
      const top = picked?.dataset.top;
      form.querySelectorAll(`[data-for-type~="${type}"] .subcats`).forEach((box) => {
        box.classList.toggle("hidden", box.dataset.parent !== top);
      });
      const label = form.querySelector("[data-from-label]");
      if (label) label.textContent = type === "transfer" ? "從哪個帳戶" : type === "income" ? "存入帳戶" : "付款帳戶";
    };
    form.addEventListener("change", sync);
    sync();

    // 日期快捷：今天、昨天；日期剛好是今天或昨天時，對應的按鈕會亮起來
    const dateInput = form.querySelector("input[name=date]");
    const pad = (n) => String(n).padStart(2, "0");
    const isoOffset = (days) => {
      const d = new Date();
      d.setDate(d.getDate() - days);
      return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    };
    const quick = [...form.querySelectorAll("[data-date-offset]")];
    const markQuick = () =>
      quick.forEach((b) => b.classList.toggle("active", dateInput.value === isoOffset(Number(b.dataset.dateOffset))));
    quick.forEach((btn) => {
      btn.addEventListener("click", () => {
        dateInput.value = isoOffset(Number(btn.dataset.dateOffset));
        markQuick();
      });
    });
    dateInput?.addEventListener("change", markQuick);
    if (dateInput) markQuick();

    const amount = form.querySelector("input[name=amount]");
    if (amount && form.dataset.autofocus === "true" && window.matchMedia("(min-width: 760px)").matches) {
      amount.focus();
    }

    // 金額算式：輸入 200+121 時顯示「= 321」，存檔時由伺服器計算
    const result = form.querySelector(".calc-result");
    const calc = () => {
      if (!amount || !result) return;
      const text = amount.value.replace(/,/g, "").replace(/[×xX]/g, "*").replace(/÷/g, "/").replace(/−/g, "-").trim();
      if (!/[+\-*/]/.test(text.replace(/^-/, "")) || !/^[\d+\-*/().\s]+$/.test(text)) { result.textContent = ""; return; }
      try {
        const v = Function(`"use strict";return (${text})`)();
        result.textContent = Number.isFinite(v) ? "= " + Math.round(v).toLocaleString() : "";
      } catch { result.textContent = ""; }
    };
    amount?.addEventListener("input", calc);
    form.querySelectorAll(".calc-op").forEach((b) => b.addEventListener("click", () => {
      amount.value = amount.value.replace(/[+\-*/]\s*$/, "") + b.dataset.op;
      amount.focus();
      calc();
    }));
    calc();

    // 選分類時，帶出這個分類上次用的帳戶（只在新增時）
    const catAccounts = form.dataset.catAccounts ? JSON.parse(form.dataset.catAccounts) : null;
    if (catAccounts) {
      form.querySelectorAll("input[name=category_id]").forEach((r) => r.addEventListener("change", () => {
        const acc = catAccounts[r.value] ?? catAccounts[r.dataset.top];
        const radio = acc && form.querySelector(`input[name=account_id][value="${acc}"]`);
        if (radio) radio.checked = true;
      }));
    }
  });

  // 圖示選擇：點選後填入輸入框
  root.querySelectorAll("[data-icon-target]").forEach((box) => {
    box.addEventListener("change", (e) => {
      const target = document.getElementById(box.dataset.iconTarget);
      if (target && e.target.value) target.value = e.target.value;
    });
  });
}

// ---------------------------------------------------------------- 換匯表單
function setupFxForms(root) {
  root.querySelectorAll("form.fx-form").forEach((form) => {
    const $ = (sel) => form.querySelector(sel);
    const ex = $('[data-fx-kind="exchange"]');
    const fromCur = ex.querySelector("select[name=from_currency]");
    const toCur = ex.querySelector("select[name=to_currency]");
    const fromAmt = ex.querySelector("input[name=from_amount]");
    const toAmt = ex.querySelector("input[name=to_amount]");
    const rate = ex.querySelector("input[name=rate]");
    const num = (el) => parseFloat((el.value || "").replace(/,/g, ""));
    const round = (v, dp) => String(Math.round(v * 10 ** dp) / 10 ** dp);

    // 匯率的意思：有新台幣時是「1 外幣 = ? 新台幣」；外幣換外幣時是「1 付出幣別 = ? 取得幣別」
    const twdSide = () => (fromCur.value === "TWD" ? "from" : toCur.value === "TWD" ? "to" : null);

    const sync = () => {
      const kind = form.querySelector("input[name=kind]:checked")?.value || "exchange";
      form.querySelectorAll("[data-fx-kind]").forEach((el) => {
        const show = el.dataset.fxKind === kind;
        el.classList.toggle("hidden", !show);
        el.querySelectorAll("input, select").forEach((i) => (i.disabled = !show));
      });
      const side = twdSide();
      const foreign = side === "from" ? toCur.value : fromCur.value;
      $("[data-rate-label]").textContent = side
        ? `匯率（1 ${foreign} = ? TWD）`
        : `匯率（1 ${fromCur.value} = ? ${toCur.value}）`;
      const accBox = $("[data-twd-only]");
      accBox.classList.toggle("hidden", !side || kind !== "exchange");
      accBox.querySelectorAll("input").forEach((i) => (i.disabled = !side || kind !== "exchange"));
      $("[data-account-label]").textContent = side === "to" ? "入帳帳戶（賣外幣換回的新台幣存到哪裡）" : "扣款帳戶";
    };

    // 自動計算：填了其中兩個，算出第三個
    const recalc = (edited) => {
      const side = twdSide();
      const r = num(rate), f = num(fromAmt), t = num(toAmt);
      if (side === "from") {          // 新台幣 → 外幣：付出 = 取得 × 匯率
        if (edited === fromAmt && f && t) rate.value = round(f / t, 6);
        else if (r && t) fromAmt.value = round(t * r, 0);
        else if (r && f) toAmt.value = round(f / r, 2);
      } else if (side === "to") {     // 外幣 → 新台幣：取得 = 付出 × 匯率
        if (edited === toAmt && f && t) rate.value = round(t / f, 6);
        else if (r && f) toAmt.value = round(f * r, 0);
        else if (r && t) fromAmt.value = round(t / r, 2);
      } else {                        // 外幣 → 外幣：取得 = 付出 × 匯率
        if (edited === toAmt && f && t) rate.value = round(t / f, 6);
        else if (r && f) toAmt.value = round(f * r, 2);
      }
    };
    [fromAmt, toAmt, rate].forEach((el) => el.addEventListener("input", () => recalc(el)));
    form.addEventListener("change", sync);
    sync();
  });
}

// ---------------------------------------------------------------- 股票表單
function setupStockForms(root) {
  root.querySelectorAll("form.stock-form").forEach((form) => {
    const rules = JSON.parse(form.dataset.feeRules || "{}");
    const names = JSON.parse(form.dataset.names || "{}");
    const dayBuys = JSON.parse(form.dataset.dayBuys || "{}");
    const q = (sel) => form.querySelector(sel);
    const num = (el) => parseFloat((el?.value || "").replace(/,/g, ""));
    const fmt = (n) => Math.round(n).toLocaleString("en-US");

    const sync = () => {
      const kind = form.querySelector("input[name=kind]:checked")?.value || "buy";
      form.querySelectorAll("[data-stock-kind]").forEach((el) => {
        const show = el.dataset.stockKind.split(" ").includes(kind);
        el.classList.toggle("hidden", !show);
      });
      // 市場：台股或外國股票（美股、日股）
      const cur = form.querySelector("input[name=currency]:checked")?.value || "TWD";
      const foreign = cur !== "TWD";
      const accId = form.querySelector("input[name=account_id]:checked")?.value;
      const settle = (rules[accId] || {}).settle || "TWD";
      form.querySelectorAll("[data-market]").forEach((el) => {
        const kindOk = !el.dataset.stockKind || el.dataset.stockKind.split(" ").includes(kind);
        el.classList.toggle("hidden", !kindOk || (el.dataset.market === "fx" ? !foreign : foreign));
      });
      form.querySelectorAll("[data-settle]").forEach((el) => el.classList.toggle("hidden", el.dataset.settle !== settle));
      form.querySelectorAll("[data-cur-label]").forEach((el) => {
        el.textContent = foreign ? `${el.dataset.curLabel}（${cur}）` : (el.dataset.twLabel || el.dataset.curLabel);
      });
      const hint = q("[data-settle-hint]");
      if (hint) hint.textContent = settle === "FX"
        ? `外幣交割：從這個帳戶的 ${cur} 部位扣款（外匯頁的庫存會跟著變）。`
        : "台幣交割：從這個帳戶扣新台幣；填實際扣款金額最準，留空就用匯率換算。";
      const sym = q("input[name=symbol]");
      sym.placeholder = cur === "USD" ? "例如 AAPL" : cur === "JPY" ? "例如 7203" : sym.dataset.twPlaceholder;
      form.querySelectorAll("[data-market-only]").forEach((el) => el.classList.toggle("hidden", el.dataset.marketOnly !== cur));
      const sh = q('[data-stock-kind~="buy"] input[name=shares]');
      if (sh) sh.placeholder = cur === "USD" ? "例如 10 或 0.5（可買零碎股）" : cur === "JPY" ? "通常是 100 股的倍數" : sh.dataset.twPlaceholder;
      // 新增現金股利（台股）：可以一次填好幾個證券戶
      const multi = !form.dataset.editing && kind === "cash_dividend" && !foreign;
      form.querySelectorAll("[data-multi]").forEach((el) => el.classList.toggle("hidden", !multi));
      form.querySelectorAll("[data-multi-hide]").forEach((el) => {
        if (multi) el.classList.add("hidden");
        else if (!el.dataset.stockKind) el.classList.remove("hidden");
      });
      // 隱藏區塊裡的欄位不送出（同名的 shares、tax 有兩個）
      form.querySelectorAll("input, select").forEach((i) => {
        const box = i.closest("[data-stock-kind], [data-market], [data-settle], [data-multi], [data-multi-hide]");
        i.disabled = !!box && box.closest(".hidden") !== null;
      });
      preview();
    };

    // 試算手續費、交易稅與交割金額（欄位留空時才自動填建議值）
    const preview = () => {
      const kind = form.querySelector("input[name=kind]:checked")?.value;
      if (kind !== "buy" && kind !== "sell") return;
      const shares = num(q('[data-stock-kind~="buy"] input[name=shares]'));
      const price = num(q("input[name=price]"));
      const accId = form.querySelector("input[name=account_id]:checked")?.value;
      const rule = rules[accId] || { discount: "1", min: 20 };
      const symbol = (q("input[name=symbol]").value || "").toUpperCase();
      const feeEl = q("input[name=fee]"), taxEl = q("input[name=tax]");
      // 這個帳戶有定期定額固定手續費時，給一顆按鈕一鍵帶入
      const fixedBtn = q("[data-fixed-fee]");
      if (fixedBtn) {
        const has = rule.fixed !== null && rule.fixed !== undefined && kind === "buy";
        fixedBtn.classList.toggle("hidden", !has);
        if (has) {
          fixedBtn.textContent = `定期定額 ${rule.fixed} 元`;
          fixedBtn.onclick = () => { feeEl.value = rule.fixed; preview(); };
        }
      }
      const cur = form.querySelector("input[name=currency]:checked")?.value || "TWD";
      if (cur !== "TWD") {  // 外國股票：手續費各家不同，不自動算；交割金額用原幣
        feeEl.placeholder = "依券商"; taxEl.placeholder = "選填";
        if (fixedBtn) fixedBtn.classList.add("hidden");
        if (!shares || !price) { q("[data-total]").textContent = "–"; return; }
        const f = num(feeEl) || 0, t = kind === "sell" ? num(taxEl) || 0 : 0;
        const total = kind === "buy" ? shares * price + f : shares * price - f - t;
        const rate = num(q("input[name=rate]"));
        q("[data-total-label]").textContent = kind === "buy" ? `交割金額（${cur}）` : `入帳金額（${cur}）`;
        q("[data-total]").textContent = total.toLocaleString("en-US", { maximumFractionDigits: 2 })
          + (rate ? `　≈ NT$ ${fmt(total * rate)}` : "");
        return;
      }
      if (!shares || !price) { q("[data-total]").textContent = "–"; return; }
      const gross = shares * price;
      const fee = Math.max(Math.floor(gross * 0.001425 * parseFloat(rule.discount)), rule.min);
      // 當沖：同一天同帳戶有買進，配對到的股數稅率減半（ETF 不減半；降稅到 2027/12/31）
      const date = q("input[name=date]")?.value || "";
      const etf = symbol.startsWith("00");
      const normalRate = etf ? 0.001 : 0.003;
      const dayRate = !etf && date >= "2017-04-28" && date <= "2027-12-31" ? 0.0015 : normalRate;
      const dayShares = kind === "sell" ? Math.min(shares, dayBuys[`${accId}|${symbol}|${date}`] || 0) : 0;
      const tax = kind === "sell"
        ? Math.floor(price * dayShares * dayRate) + Math.floor(price * (shares - dayShares) * normalRate) : 0;
      const dtNote = q("[data-day-trade]");
      if (dtNote) {
        dtNote.textContent = dayShares ? `當沖 ${dayShares.toLocaleString("en-US")} 股，交易稅以 ${dayRate * 100}% 計` : "";
        dtNote.classList.toggle("hidden", !dayShares);
      }
      feeEl.placeholder = `建議 ${fee}`;
      taxEl.placeholder = `建議 ${tax}`;
      const useFee = feeEl.value === "" ? fee : num(feeEl);
      const useTax = kind === "sell" ? (taxEl.value === "" ? tax : num(taxEl)) : 0;
      const total = kind === "buy" ? Math.round(gross) + useFee : Math.round(gross) - useFee - useTax;
      q("[data-total-label]").textContent = kind === "buy" ? "交割金額（從帳戶扣款）" : "交割金額（存入帳戶）";
      q("[data-total]").textContent = fmt(total);
    };

    // 美股股利：把填的稅前金額拆成實際入帳（70%）和預扣稅（30%）
    form.querySelectorAll("[data-withhold]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const amt = q('[data-stock-kind="cash_dividend"] input[name=amount]');
        const tax = btn.closest("label").querySelector("input[name=tax]");
        const gross = num(amt);
        if (!gross) { amt.focus(); return; }
        const withheld = Math.round(gross * parseFloat(btn.dataset.withhold) * 100) / 100;
        tax.value = withheld.toFixed(2);
        amt.value = (Math.round((gross - withheld) * 100) / 100).toFixed(2);
        preview();
      });
    });

    // 股利：除息日前一天的持股 × 每股配息
    form.querySelectorAll("[data-div-calc]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const sym = q("input[name=symbol]").value.trim();
        const ex = q("input[name=ex_date]").value;
        const per = num(q("input[name=per_share]"));
        const hint = q("[data-div-hint]");
        if (!sym || !ex || !per) { hint.textContent = "請先填股票代號、除息日和每股配息。"; return; }
        const r = await fetch(`/stocks/dividend-shares?symbol=${encodeURIComponent(sym)}&ex_date=${ex}`);
        const shares = r.ok ? await r.json() : {};
        const fee = num(q("input[name=div_fee]")) || 0;
        const calc = (id) => (shares[id] ? Math.round(parseFloat(shares[id]) * per) : 0);
        const multiBox = q("[data-multi]");
        if (multiBox && !multiBox.classList.contains("hidden")) {
          // 各自存進交割戶：每戶都扣匯費；合併匯款只扣一次，扣在存入帳戶那一戶，沒有的話扣在第一個有持股的
          const to = q("select[name=cash_account_id]")?.value;
          const feeAcc = to && shares[to] ? to
            : [...form.querySelectorAll("[data-multi-amount]")].map((i) => i.dataset.multiAmount).find((id) => shares[id]);
          form.querySelectorAll("[data-multi-amount]").forEach((i) => {
            const id = i.dataset.multiAmount;
            const v = calc(id) ? calc(id) - (!to || id === feeAcc ? fee : 0) : 0;
            i.value = v ? String(v) : "";
            const label = q(`[data-multi-shares="${id}"]`);
            if (label) label.textContent = shares[id] ? `${fmt(parseFloat(shares[id]))} 股` : "";
          });
        } else {
          const acc = form.querySelector("input[name=account_id]:checked")?.value;
          const amt = q('[data-stock-kind="cash_dividend"][data-multi-hide] input[name=amount]');
          if (amt && acc) amt.value = calc(acc) ? String(calc(acc) - fee) : "";
        }
        const n = Object.keys(shares).length;
        hint.textContent = n ? "已填入理論金額，請照實際入帳改。" : "除息日前一天沒有持股。";
        preview();
      });
    });

    // 輸入代號時，自動帶出之前用過的名稱
    q("input[name=symbol]").addEventListener("change", (e) => {
      const code = e.target.value.trim().toUpperCase();
      e.target.value = code;
      if (names[code] && !q("input[name=name]").value) q("input[name=name]").value = names[code];
      preview();
    });
    form.addEventListener("input", preview);
    form.addEventListener("change", sync);
    sync();
  });
}

// ---------------------------------------------------------------- 複製給 AI
// 組合「關於我＋資料＋問題＋回答原則」複製到剪貼簿；「關於我」只存在這台裝置的 localStorage，不送到伺服器
function setupAiCopy(root) {
  root.querySelectorAll(".ai-copy").forEach((box) => {
    const bg = box.querySelector("[name=background]");
    const question = box.querySelector("[name=question]");
    const data = box.querySelector("[name=data]");
    const rules = box.querySelector("[name=with_rules]");
    const KEY = "ai-copy-background";
    bg.value = localStorage.getItem(KEY) || "";
    bg.addEventListener("input", () => localStorage.setItem(KEY, bg.value));
    const pick = () => { question.value = box.querySelector("[name=qtype]:checked")?.value || ""; };
    box.querySelectorAll("[name=qtype]").forEach((r) => r.addEventListener("change", () => { pick(); question.focus(); }));
    pick();
    const compose = () => [
      bg.value.trim() ? `【關於我】${bg.value.trim()}` : "",
      "【資料】以下是我去除個資後的財務資料（只有比例，沒有金額）：\n" + data.value.trim(),
      `【問題】${question.value.trim() || "（請在這裡寫你的問題）"}`,
      rules.checked ? "【回答方式】" + box.dataset.instructions : "",
    ].filter(Boolean).join("\n\n");
    box.querySelector("[data-ai-copy]").addEventListener("click", async () => {
      const text = compose();
      try {
        await navigator.clipboard.writeText(text);
      } catch {  // 不是 https（例如區網 http）時沒有剪貼簿 API：改用舊方法
        const ta = document.createElement("textarea");
        ta.value = text; document.body.appendChild(ta); ta.select();
        document.execCommand("copy"); ta.remove();
      }
      box.querySelector("[data-ai-copied]").classList.remove("hidden");
    });
  });
}

// ---------------------------------------------------------------- 拖曳排序
// <ul data-sortable="網址"> 裡的 <li data-id> 可以按住 .drag-handle 拖曳，放開後把新順序 POST 出去
function setupSortable(root) {
  root.querySelectorAll("ul[data-sortable]").forEach((list) => {
    // 列是 <a> 連結：瀏覽器原生的「拖曳連結」會觸發 pointercancel，把我們的拖曳中斷，所以關掉
    list.addEventListener("dragstart", (e) => e.preventDefault());
    list.querySelectorAll(".drag-handle").forEach((handle) => {
      handle.addEventListener("mousedown", (e) => e.preventDefault());
      handle.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); });
      handle.addEventListener("pointerdown", (e) => {
        e.preventDefault();
        const item = handle.closest("li");
        const before = [...list.children].map((li) => li.dataset.id).join(",");
        item.classList.add("dragging");
        const move = (ev) => {
          const over = [...list.children].find((li) => {
            if (li === item) return false;
            const r = li.getBoundingClientRect();
            return ev.clientY > r.top && ev.clientY < r.bottom;
          });
          if (!over) return;
          const r = over.getBoundingClientRect();
          list.insertBefore(item, ev.clientY < r.top + r.height / 2 ? over : over.nextSibling);
        };
        const up = () => {
          window.removeEventListener("pointermove", move);
          window.removeEventListener("pointerup", up);
          window.removeEventListener("pointercancel", up);
          item.classList.remove("dragging");
          const ids = [...list.children].map((li) => li.dataset.id).join(",");
          if (ids === before) return;
          fetch(list.dataset.sortable, {
            method: "POST",
            headers: { "Content-Type": "application/x-www-form-urlencoded" },
            body: new URLSearchParams({ ids }),
          }).then((res) => { if (!res.ok) location.reload(); });
        };
        window.addEventListener("pointermove", move);
        window.addEventListener("pointerup", up);
        window.addEventListener("pointercancel", up);
      });
    });
  });
}

document.addEventListener("DOMContentLoaded", () => {
  setupSortable(document);
  setupForms(document);
  setupFxForms(document);
  setupStockForms(document);
  setupAiCopy(document);
});

// 分類頁「N 筆紀錄」小視窗 & 手機底部「更多」選單：點外面（或點了某一筆）就收起來
document.addEventListener("click", (e) => {
  document.querySelectorAll("details.cat-pop[open]").forEach((d) => {
    if (!d.contains(e.target) || e.target.closest(".cat-pop-row")) d.removeAttribute("open");
  });
  document.querySelectorAll("details.nav-more[open]").forEach((d) => {
    if (!d.contains(e.target)) d.removeAttribute("open");
  });
});

// ---------------------------------------------------------------- 全域載入條、防連點、錯誤提示
let _toastTimer = null;
function showToast(msg, isError = false) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.toggle("toast-error", isError);
  el.classList.add("show");
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => el.classList.remove("show"), 2200);
}

(() => {
  let inflight = 0;
  const locked = new WeakMap();
  const unlock = (elt) => {
    const btns = locked.get(elt);
    if (!btns) return;
    btns.forEach((b) => (b.disabled = false));
    locked.delete(elt);
  };
  const endReq = (e) => {
    inflight = Math.max(0, inflight - 1);
    if (!inflight) document.body.classList.remove("is-loading");
    unlock(e.detail?.elt);
  };
  document.addEventListener("htmx:beforeRequest", (e) => {
    inflight += 1;
    document.body.classList.add("is-loading");
    const elt = e.detail?.elt;
    if (elt && elt.tagName === "FORM") {
      const btns = [...elt.querySelectorAll('button[type="submit"]:not(:disabled), button:not([type]):not(:disabled)')];
      btns.forEach((b) => (b.disabled = true));
      locked.set(elt, btns);
    }
  });
  // afterRequest 成功或失敗都會觸發，所以錯誤事件只負責提示，不再扣計數
  document.addEventListener("htmx:afterRequest", endReq);
  document.addEventListener("htmx:sendError", () => {
    showToast("連線失敗，請稍後再試", true);
  });
  document.addEventListener("htmx:responseError", (e) => {
    const status = e.detail?.xhr?.status || 0;
    if (status >= 500) showToast("系統發生錯誤，請稍後再試", true);
  });
  // 一般 POST 表單防連點（例如立即更新行情、固定收支記下）
  document.addEventListener("submit", (e) => {
    const form = e.target;
    if (!(form instanceof HTMLFormElement) || form.hasAttribute("hx-post") || form.method.toLowerCase() !== "post") return;
    const submitter = e.submitter;
    setTimeout(() => {
      if (e.defaultPrevented) return;
      form.querySelectorAll('button[type="submit"], button:not([type])').forEach((b) => (b.disabled = true));
      if (form.classList.contains("market-update") && submitter) submitter.textContent = "更新中…";
    }, 0);
  });
  // 用「上一頁」回到快取的頁面時，把送出時停用的按鈕恢復
  window.addEventListener("pageshow", (e) => {
    if (!e.persisted) return;
    document.querySelectorAll("form button:disabled").forEach((b) => (b.disabled = false));
    document.querySelectorAll(".market-update button").forEach((b) => (b.textContent = "⟳ 立即更新"));
  });
  // 明細搜尋框按「×」清空時自動恢復清單
  document.addEventListener("search", (e) => {
    const inp = e.target;
    if (inp instanceof HTMLInputElement && inp.name === "q" && inp.value === "" && inp.defaultValue !== "") {
      inp.form?.submit();
    }
  });
})();
