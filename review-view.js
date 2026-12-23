/**
 * GT7 Telemetry Dashboard - REVIEW ビュー (P1-3 A案)
 *
 * gt7data/ の過去ラップを一覧・選択し、距離基準チャートで重畳比較する
 * 走行後レビュー用ビュー。設計: docs/P1詳細計画書_セッションレビューと
 * 保存ポリシー_20260716.md §2.2（時間軸は 2026-07-16 訂正注記どおり
 * timestamp のクランプ付き累積経過秒で v1/v2 統一）。
 *
 * 設計原則:
 *  - ライブ経路に不フック: websocket.js のメッセージ処理・update* 関数を
 *    一切呼ばず、フックもしない。データ取得は /api/laps の fetch のみ。
 *  - 既存シンボル無改変: 本ファイルの全トップレベル名は review 接頭辞
 *    (衝突ゼロを全ファイル grep で確認)。既存関数は読み取り参照のみ
 *    (resampleByDist / STEP / formatLapTime、全て typeof ガード付き)。
 *  - ビュー切替は既存機構踏襲: 隠しプロキシ #review-mode-btn を本ファイルが
 *    配線し、menu.js のツールバーが .click() プロキシ + MutationObserver で
 *    状態同期する(drive-view.js と同型)。
 *
 * @module review-view
 * @depends telemetry-analysis.js (resampleByDist — 純関数を読み取り利用)
 * @depends ui_components.js (formatLapTime)
 */

/* ================================================================
 *  定数
 * ================================================================ */
// 距離グリッド[m]。telemetry-analysis.js の STEP と同値を既定とし、
// 参照可能ならそちらを使う(再宣言はしない)
const REVIEW_STEP_FALLBACK_M = 10;
// 1フレーム弦長がこれ超は瞬間移動(pit/respawn)として距離加算スキップ
// (telemetry-analysis.js DISCONTINUITY_M と同じ値・同じ意味)
const REVIEW_DISCONTINUITY_M = 120;
// サンプル間の受信時刻差がこれ以上は記録中断(メニュー等)として時間加算スキップ
// (main.py LAP_DURATION_GAP_S と同じ値・同じ意味)
const REVIEW_TIME_GAP_S = 2.0;
// 一覧取得の1ページ件数(APIの limit 上限)。全件をページングで逐次取得する。
// 旧実装の固定上限500件は、本番1,085件で最古期(v1世代)が一覧・日付フィルタ・
// BEST基準のいずれからも到達不能になる不具合だった(査の実機検証 #125 で検出)。
// 現本番全件で約163KB、B案ローテーション上限(20GB≒約3,100件)でも軽量。
const REVIEW_LIST_PAGE = 1000;
// 詳細取得の間引き(60Hz→約10Hz)
const REVIEW_FETCH_EVERY = 6;
// 取得するフィールド(既定の集合 + 運転支援の作動ビット aids。#628)
const REVIEW_FETCH_FIELDS = 'timestamp,current_laptime,speed_kmh,throttle_pct,brake_pct,position_x,position_z,' +
    'gear,lap_count,last_laptime,aids';
const REVIEW_AID_COLORS = { tcs: 'rgba(232, 161, 61, 0.6)', abs: 'rgba(61, 155, 255, 0.6)' };   // #603 と同じ色
const REVIEW_AID_STRIP_PX = 5;   // 帯の高さ(CSS px)。A を上段、B を下段に描く

const REVIEW_VIEW_STORAGE_VALUE = 'review';

// 重ね書き(#554): A/B に加えて、速度とペダル入力のチャートへ重ねるラップの最大本数と系列色。
// A=青・B=緑・差分=橙・ブレーキ=赤と区別できる色にする(uPlot は CSS 変数を解決しないため実値)
const REVIEW_OVERLAY_MAX = 5;
const REVIEW_OVERLAY_COLORS = ['#B48CFF', '#2EC4B6', '#E6D84A', '#FF8FB8', '#9AA5B1'];

/* ================================================================
 *  状態(単一オブジェクト)
 * ================================================================ */
const reviewState = {
    active: false,
    initialized: false,     // 初回表示時の lazy-init 済みフラグ
    els: null,
    laps: [],               // /api/laps の一覧(メタ)
    lapsByFile: {},         // file -> 一覧メタ
    detailCache: {},        // file -> {meta, res, raw} (取得済み詳細)。古いものは本体(res/raw)を捨てて meta だけ残す
    detailLru: [],          // detailCache のうち本体を持つ file を、使った順に(末尾が最新)
    selA: null,             // 比較対象ファイル名
    selB: null,             // 基準ファイル名
    overlay: [],            // 重ね書きするファイル名(選択順、最大 REVIEW_OVERLAY_MAX。A/B とは別枠)
    segMarks: { bounds: null, band: null },   // #565: チャート上の区間の境界(距離グリッド index の配列)と、強調中の区間 [i0, i1]
    aidBands: null,         // #628: ペダル入力チャートに描く TCS / ABS の作動区間 {a: ranges, b: ranges}
    charts: null            // {speed, delta, inputs} uPlot インスタンス(A-5)
};

/* ================================================================
 *  DOM キャッシュ・ビュー切替 (A-3)
 * ================================================================ */

/**
 * DOM 要素をキャッシュ(初回のみ)
 */
function ensureReviewEls() {
    if (reviewState.els) {
        return reviewState.els;
    }
    reviewState.els = {
        btn: document.getElementById('review-mode-btn'),
        root: document.getElementById('review-root'),
        sidebarHead: document.getElementById('review-sidebar-head'),
        filterDate: document.getElementById('review-filter-date'),
        filterCar: document.getElementById('review-filter-car'),
        btnBest: document.getElementById('review-btn-best'),
        listStatus: document.getElementById('review-list-status'),
        lapList: document.getElementById('review-lap-list'),
        sumA: document.getElementById('review-sum-a'),
        sumB: document.getElementById('review-sum-b'),
        sumDelta: document.getElementById('review-sum-delta'),
        sumCourse: document.getElementById('review-sum-course'),
        ovLegend: document.getElementById('review-overlay-legend')
    };
    return reviewState.els;
}

/**
 * REVIEW ビューを適用する。
 * ON: body.review-mode 付与(review.css がライブ表示を隠す)。DRIVE 中なら
 *     プロキシ経由で ANALYSIS に戻してから重ねる(排他)。初回は一覧を読み込む。
 * OFF: 解除して localStorage は 'analysis' に戻す。
 * @param {boolean} on
 */
function applyReviewMode(on) {
    reviewState.active = on;
    document.body.classList.toggle('review-mode', on);

    const els = ensureReviewEls();
    if (els.btn) {
        els.btn.textContent = 'REVIEW';
        els.btn.classList.toggle('active', on);
        els.btn.setAttribute('aria-pressed', String(on));
    }

    if (on) {
        // 排他: DRIVE が下敷きだと復帰時の見た目が不定になるため ANALYSIS へ戻す
        const viewBtn = document.getElementById('view-mode-btn');
        if (viewBtn && viewBtn.classList.contains('active')) {
            viewBtn.click();
        }
    }

    gtStorageSet(GT_VIEW_MODE_STORAGE_KEY, on ? REVIEW_VIEW_STORAGE_VALUE : 'analysis');   // 保存できない環境では永続化しない

    if (on && !reviewState.initialized) {
        reviewState.initialized = true;
        reviewLoadList();
    }

    // 表示に戻ったチャートの再リサイズを促す(drive-view.js と同じ作法)
    setTimeout(function() {
        window.dispatchEvent(new Event('resize'));
    }, 250);
}

/**
 * 起動時初期化: プロキシ配線・保存ビューの復元・DRIVE切替の監視。
 * 本ファイル末尾から一度だけ呼ばれる(自己初期化。app.js は無改変)。
 */
function initReviewView() {
    const els = ensureReviewEls();
    if (!els.btn || !els.root) {
        return; // 要素が無い環境では何もしない(既存作法)
    }

    els.btn.addEventListener('click', function() {
        applyReviewMode(!reviewState.active);
    });

    // DRIVE/ANALYSIS 側が切り替えられたら REVIEW を降ろす(排他の逆方向)
    const viewBtn = document.getElementById('view-mode-btn');
    if (viewBtn && typeof MutationObserver === 'function') {
        const mo = new MutationObserver(function() {
            if (reviewState.active && viewBtn.classList.contains('active')) {
                applyReviewMode(false);
            }
        });
        mo.observe(viewBtn, { attributes: true, attributeFilter: ['class'] });
    }

    // 一覧ペインの配線(A-4)
    if (els.filterDate) {
        els.filterDate.addEventListener('change', function() {
            reviewRenderList();
        });
    }
    if (els.filterCar) {
        els.filterCar.addEventListener('change', function() {
            reviewRenderList();
        });
    }
    if (els.btnBest) {
        els.btnBest.addEventListener('click', function() {
            reviewSelectBest();
        });
    }
    reviewInjectImportControls(els);

    // 保存ビューの復元。drive-view.js は 'review' を知らないため ANALYSIS で
    // 初期化しており、ここで REVIEW を上書き復元する(読込順で本処理が後)
    if (gtStorageGet(GT_VIEW_MODE_STORAGE_KEY) === REVIEW_VIEW_STORAGE_VALUE) {
        applyReviewMode(true);
    }
}

/* ================================================================
 *  インポート (#177/#178)
 * ================================================================ */

/**
 * インポートUI(「インポート済みを表示」チェックボックス+アップロードボタン+
 * 隠しファイル入力)を review-sidebar-head へ動的注入する。index.html は
 * 無改変のまま、既存のカードグループ注入・CSVボタン注入(#175)と同じ
 * 「機能はJSが自己配線する」作法を踏襲する。initReviewView から一度だけ呼ぶ。
 * @param {object} els ensureReviewEls() のキャッシュ
 */
function reviewInjectImportControls(els) {
    if (!els.sidebarHead || document.getElementById('review-include-imported')) {
        return; // 対象コンテナが無い、または注入済み(多重初期化ガード)
    }

    const toggleLabel = document.createElement('label');
    toggleLabel.className = 'review-import-toggle';
    toggleLabel.title = 'gt7data_imported/ のインポート済みラップを一覧に混在表示する(既定は非表示)';

    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.id = 'review-include-imported';
    checkbox.addEventListener('change', function() {
        reviewLoadList();
    });

    toggleLabel.appendChild(checkbox);
    toggleLabel.appendChild(document.createTextNode('インポート済みを表示'));

    const fileInput = document.createElement('input');
    fileInput.type = 'file';
    fileInput.id = 'review-import-file';
    fileInput.accept = '.csv';
    fileInput.style.display = 'none';
    fileInput.addEventListener('change', function() {
        if (fileInput.files && fileInput.files[0]) {
            reviewUploadImportFile(fileInput.files[0]);
        }
        fileInput.value = ''; // 同一ファイルの連続選択でも change を発火させる
    });

    const importBtn = document.createElement('button');
    importBtn.type = 'button';
    importBtn.id = 'review-import-btn';
    importBtn.textContent = 'CSVインポート';
    importBtn.title = '本ツールが出力したCSV(#174/#175形式)を取り込む(gt7data_imported/へ分離保存)';
    importBtn.addEventListener('click', function() {
        fileInput.click();
    });

    els.sidebarHead.appendChild(toggleLabel);
    els.sidebarHead.appendChild(importBtn);
    els.sidebarHead.appendChild(fileInput);

    els.includeImported = checkbox;
    els.importBtn = importBtn;
    els.importFile = fileInput;
}

/**
 * 選択されたCSVファイルを /api/laps/import へアップロードする。
 * 成功時は「インポート済みを表示」を自動でONにし一覧を再読込する(直後に
 * 結果が見えないと分かりにくいため)。失敗時はサーバのエラーメッセージを
 * ステータス欄にそのまま表示する(main.py側の検証メッセージが最終文言)。
 * @param {File} file
 */
function reviewUploadImportFile(file) {
    const els = ensureReviewEls();
    if (els.listStatus) {
        els.listStatus.textContent = 'インポート中… (' + file.name + ')';
    }
    if (els.importBtn) {
        els.importBtn.disabled = true;
    }

    const formData = new FormData();
    formData.append('file', file);

    fetch('/api/laps/import', { method: 'POST', body: formData })
        .then(function(res) {
            return res.json().then(function(body) {
                if (!res.ok) {
                    throw new Error(body.error || ('HTTP ' + res.status));
                }
                return body;
            });
        })
        .then(function(body) {
            if (els.listStatus) {
                els.listStatus.textContent =
                    'インポート完了: ' + body.file + ' (' + body.samples + '件)';
            }
            if (els.includeImported) {
                els.includeImported.checked = true;
            }
            // reviewLoadList() は直後に listStatus を「読込中…」で上書きするため、
            // 完了メッセージが視認できるよう一呼吸置いてから一覧を再読込する。
            setTimeout(reviewLoadList, 1200);
        })
        .catch(function(err) {
            if (els.listStatus) {
                els.listStatus.textContent = 'インポート失敗: ' + err.message;
            }
        })
        .then(function() {
            if (els.importBtn) {
                els.importBtn.disabled = false;
            }
        });
}

/* ================================================================
 *  ラップ一覧 (A-4)
 * ================================================================ */

/**
 * /api/laps から全件を offset ページングで逐次取得して描画する。
 * 取得中もページごとに進捗をステータス表示する。ページ間で新規記録により
 * 重複が生じ得るため file 名でデデュープする。
 * include_imported(#177/#178): 「インポート済みを表示」チェック時のみ
 * 全ページ共通で付与する(既定は付与せず、サーバ既定動作=gt7data/のみと一致)。
 */
function reviewLoadList() {
    const els = ensureReviewEls();
    if (els.listStatus) {
        els.listStatus.textContent = '一覧を読込中…';
    }

    const collected = [];
    const seen = {};
    const includeImported = !!(els.includeImported && els.includeImported.checked);
    const importedQuery = includeImported ? '&include_imported=true' : '';

    const fetchPage = function(offset) {
        return fetch('/api/laps?limit=' + REVIEW_LIST_PAGE + '&offset=' + offset + importedQuery)
            .then(function(res) {
                if (!res.ok) {
                    throw new Error('HTTP ' + res.status);
                }
                return res.json();
            })
            .then(function(body) {
                const page = body.laps || [];
                page.forEach(function(lap) {
                    if (!seen[lap.file]) {
                        seen[lap.file] = true;
                        collected.push(lap);
                    }
                });
                if (els.listStatus) {
                    els.listStatus.textContent =
                        '一覧を読込中… ' + collected.length + '/' + body.total;
                }
                // 全件到達(または空ページ=これ以上ない)まで次ページへ
                if (collected.length < body.total && page.length > 0) {
                    return fetchPage(offset + page.length);
                }
                return body.total;
            });
    };

    fetchPage(0)
        .then(function(total) {
            // recorded_at 降順を全件で保証(ページ間の追記ずれ対策)
            collected.sort(function(a, b) {
                return a.recorded_at < b.recorded_at ? 1 : -1;
            });
            reviewState.laps = collected;
            reviewState.lapsByFile = {};
            reviewState.laps.forEach(function(lap) {
                reviewState.lapsByFile[lap.file] = lap;
            });
            reviewPopulateDateFilter();
            reviewRenderList();
            if (els.listStatus) {
                els.listStatus.textContent =
                    '全' + reviewState.laps.length + '件を表示' +
                    (reviewState.laps.length !== total
                        ? '(取得時点の総数: ' + total + ')' : '');
            }
        })
        .catch(function(err) {
            // 静的配信(バックエンド無し)や API 障害時はエラー表示のみ。
            // ライブ表示側には一切影響しない。
            if (els.listStatus) {
                els.listStatus.textContent = '一覧を取得できません (' + err.message + ')';
            }
        });
}

/**
 * 一覧の記録日から日付フィルタの選択肢を生成する。
 */
function reviewPopulateDateFilter() {
    const els = ensureReviewEls();
    if (!els.filterDate) {
        return;
    }
    const days = [];
    reviewState.laps.forEach(function(lap) {
        const day = lap.recorded_at.slice(0, 10);
        if (days.indexOf(day) === -1) {
            days.push(day);
        }
    });
    // 既存選択を保ちながら再構築
    const current = els.filterDate.value;
    els.filterDate.innerHTML = '';
    const optAll = document.createElement('option');
    optAll.value = '';
    optAll.textContent = '全日付';
    els.filterDate.appendChild(optAll);
    days.forEach(function(day) {
        const opt = document.createElement('option');
        opt.value = day;
        opt.textContent = day;
        els.filterDate.appendChild(opt);
    });
    if (current && days.indexOf(current) !== -1) {
        els.filterDate.value = current;
    }
    reviewPopulateCarFilter(els);
}

/** 車種の絞り込みの候補(#627)。一覧に出る順(新しい順)で、件数つき。既存の選択は保つ。 */
function reviewPopulateCarFilter(els) {
    if (!els.filterCar) {
        return;
    }
    const counts = {};
    const order = [];
    reviewState.laps.forEach(function(lap) {
        const id = String(lap.car_id);
        if (!(id in counts)) {
            counts[id] = 0;
            order.push(id);
        }
        counts[id]++;
    });
    const current = els.filterCar.value;
    els.filterCar.innerHTML = '';
    const optAll = document.createElement('option');
    optAll.value = '';
    optAll.textContent = '全車種';
    els.filterCar.appendChild(optAll);
    order.forEach(function(id) {
        const opt = document.createElement('option');
        opt.value = id;
        opt.textContent = 'CAR ' + id + ' (' + counts[id] + ')';
        els.filterCar.appendChild(opt);
    });
    if (current && order.indexOf(current) !== -1) {
        els.filterCar.value = current;
    }
}

/** 一覧の絞り込み(日付・車種)に、この周回が合うか。 */
function reviewMatchesFilter(lap, els) {
    const day = els.filterDate ? els.filterDate.value : '';
    const car = els.filterCar ? els.filterCar.value : '';
    if (day && lap.recorded_at.slice(0, 10) !== day) {
        return false;
    }
    if (car && String(lap.car_id) !== car) {
        return false;
    }
    return true;
}

// 日ごとの折りたたみ(#627): 開閉の状態(day -> true=折りたたみ)を保存する。記録が無い日は、最新の日だけ開く
const REVIEW_COLLAPSE_STORAGE_KEY = 'gt7.reviewCollapsedDays';

function reviewIsDayCollapsed(day, newestDay) {
    const saved = gtStorageGetJSON(REVIEW_COLLAPSE_STORAGE_KEY, {}) || {};
    if (typeof saved[day] === 'boolean') {
        return saved[day];
    }
    return day !== newestDay;
}

function reviewToggleDay(day, newestDay) {
    const saved = gtStorageGetJSON(REVIEW_COLLAPSE_STORAGE_KEY, {}) || {};
    saved[day] = !reviewIsDayCollapsed(day, newestDay);
    gtStorageSetJSON(REVIEW_COLLAPSE_STORAGE_KEY, saved);
    reviewRenderList();
}

/**
 * 現在のフィルタで一覧を描画する(日付グループ見出し付き)。
 */
function reviewRenderList() {
    const els = ensureReviewEls();
    if (!els.lapList) {
        return;
    }
    els.lapList.innerHTML = '';

    const visible = reviewState.laps.filter(function(lap) { return reviewMatchesFilter(lap, els); });
    const perDay = {};
    visible.forEach(function(lap) {
        const day = lap.recorded_at.slice(0, 10);
        perDay[day] = (perDay[day] || 0) + 1;
    });
    const newestDay = visible.length ? visible[0].recorded_at.slice(0, 10) : null;

    let currentDay = null;
    let collapsed = false;
    visible.forEach(function(lap) {
        const day = lap.recorded_at.slice(0, 10);
        if (day !== currentDay) {
            currentDay = day;
            collapsed = reviewIsDayCollapsed(day, newestDay);
            const head = document.createElement('div');
            head.className = 'review-day-head';
            head.dataset.day = day;
            head.setAttribute('role', 'button');
            head.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
            head.textContent = (collapsed ? '▸ ' : '▾ ') + day + ' (' + perDay[day] + ')';
            head.addEventListener('click', function() { reviewToggleDay(day, newestDay); });
            els.lapList.appendChild(head);
        }
        const item = reviewBuildLapItem(lap);
        if (collapsed) {
            item.classList.add('day-collapsed');   // 折りたたみ中は隠すだけ(A/B・重ね書きの参照は保つ)
        }
        els.lapList.appendChild(item);
    });

    if (!els.lapList.children.length) {
        const empty = document.createElement('div');
        empty.className = 'review-day-head';
        empty.textContent = '該当ラップなし';
        els.lapList.appendChild(empty);
    }
}

/**
 * 一覧の1行を生成する。
 * @param {Object} lap - /api/laps のメタ1件
 * @returns {Element}
 */
function reviewBuildLapItem(lap) {
    const item = document.createElement('div');
    item.className = 'review-lap-item';
    item.setAttribute('role', 'option');
    item.dataset.file = lap.file;
    if (lap.file === reviewState.selA) {
        item.classList.add('sel-a');
    } else if (lap.file === reviewState.selB) {
        item.classList.add('sel-b');
    }
    const ovIdx = reviewState.overlay.indexOf(lap.file);
    if (ovIdx >= 0) {
        item.classList.add('sel-ov');
        item.style.setProperty('--ov-color', REVIEW_OVERLAY_COLORS[ovIdx]);
    }

    const badge = document.createElement('span');
    badge.className = 'review-lap-badge';
    badge.textContent = lap.file === reviewState.selA ? 'A'
        : (lap.file === reviewState.selB ? 'B' : '');

    item.appendChild(badge);

    // インポート済みラップの視覚区別(#177/#178調査報告§2-2)。既定は
    // include_imported 未指定のため通常は出現しない(サーバ側opt-in)。
    if (lap.source === 'imported') {
        const importedBadge = document.createElement('span');
        importedBadge.className = 'review-lap-badge-imported';
        importedBadge.textContent = 'IMPORTED';
        importedBadge.title = 'gt7data_imported/ から取り込まれたラップ(実記録データとは分離管理)';
        item.appendChild(importedBadge);
    }

    const time = document.createElement('span');
    time.className = 'review-lap-time';
    time.textContent = lap.recorded_at.slice(11, 19);

    const label = document.createElement('span');
    const detail = reviewState.detailCache[lap.file];
    const laptime = detail && detail.meta.laptime_ms_approx;
    label.textContent = 'Lap' + lap.lap_number +
        (laptime && typeof formatLapTime === 'function'
            ? ' ' + formatLapTime(laptime) : '') +
        (detail && detail.meta.multi_course ? ' ⚠複数コース' : '');   // セッションをまたいだ古い記録(#617)

    const meta = document.createElement('span');
    meta.className = 'review-lap-meta';
    meta.textContent = 'CAR ' + lap.car_id + ' / ' +
        (lap.size_bytes / 1e6).toFixed(1) + 'MB';

    item.appendChild(time);
    item.appendChild(label);
    item.appendChild(meta);

    // 重ね書き(#554): A/B とは別に、速度・ペダル入力のチャートへ重ねるラップを選ぶ。
    // A/B に選ばれている行は、すでに描かれているため出さない。行クリック(A/B選択)とは分離。
    if (lap.file !== reviewState.selA && lap.file !== reviewState.selB) {
        const ov = document.createElement('button');
        ov.type = 'button';
        ov.className = 'review-lap-ov';
        ov.setAttribute('aria-pressed', ovIdx >= 0 ? 'true' : 'false');
        ov.textContent = ovIdx >= 0 ? String(ovIdx + 1) : '＋';
        ov.title = ovIdx >= 0
            ? '重ね書きから外す'
            : '速度・ペダル入力のチャートに重ねて表示(最大' + REVIEW_OVERLAY_MAX + '本)';
        ov.addEventListener('click', function(e) {
            e.stopPropagation();
            reviewToggleOverlay(lap.file);
        });
        item.appendChild(ov);
    }

    // 全カード再生の入口(#133/#134 采決裁#2)。行クリック(A/B選択)とは分離。
    // replay-mode.js 不在環境ではボタンを出さない(既存の縮退作法)
    if (typeof replayStart === 'function') {
        const play = document.createElement('button');
        play.type = 'button';
        play.className = 'review-lap-play';
        play.textContent = '▶';
        play.title = 'このラップを全カードで再生';
        play.addEventListener('click', function(e) {
            e.stopPropagation();
            replayStart(lap.file);
        });
        item.appendChild(play);
    }

    // CSVダウンロード(#174/#175)。自前形式の単純出力(他ソフト形式との互換性は未検証)。
    // 行クリック(A/B選択)とは分離。ブラウザネイティブのdownload属性でトリガー(#174仕様書§4)。
    const csvLink = document.createElement('a');
    csvLink.className = 'review-lap-csv';
    csvLink.href = '/api/laps/' + encodeURIComponent(lap.file) + '?format=csv';
    csvLink.download = lap.file.replace(/\.json$/, '.csv');
    csvLink.textContent = '⬇ CSV';
    csvLink.title = 'このラップをCSVでダウンロード（自前形式。他ソフトとの互換性は未検証）';
    csvLink.addEventListener('click', function(e) {
        e.stopPropagation();
    });
    item.appendChild(csvLink);

    item.addEventListener('click', function() {
        reviewToggleSelect(lap.file);
    });
    return item;
}

/**
 * 行クリックによる A/B 選択のトグル。
 * 未選択→A、A選択済み→B、選択中の行を再クリック→解除。
 * @param {string} file
 */
function reviewToggleSelect(file) {
    if (reviewState.selA === file) {
        reviewState.selA = null;
    } else if (reviewState.selB === file) {
        reviewState.selB = null;
    } else if (!reviewState.selA) {
        reviewState.selA = file;
    } else if (!reviewState.selB) {
        reviewState.selB = file;
    } else {
        // 両方埋まっている場合は A を置き換える(直近の関心が比較対象)
        reviewState.selA = file;
    }
    // A/B に選ばれたラップは重ね書きから外す(二重に描かない)
    reviewState.overlay = reviewState.overlay.filter(function(f) {
        return f !== reviewState.selA && f !== reviewState.selB;
    });
    reviewRenderList();
    reviewUpdateComparison();
}

/**
 * 重ね書き(#554)の追加/解除。A/B に選ばれているラップ・上限超過は追加しない。
 * @param {string} file
 */
function reviewToggleOverlay(file) {
    const els = ensureReviewEls();
    const i = reviewState.overlay.indexOf(file);
    if (i >= 0) {
        reviewState.overlay.splice(i, 1);
    } else if (file === reviewState.selA || file === reviewState.selB) {
        return;
    } else if (reviewState.overlay.length >= REVIEW_OVERLAY_MAX) {
        if (els.listStatus) {
            els.listStatus.textContent = '重ね書きは最大' + REVIEW_OVERLAY_MAX + '本までです';
        }
        return;
    } else {
        reviewState.overlay.push(file);
    }
    reviewRenderList();
    reviewUpdateComparison();
}

/**
 * 「BEST基準」: 表示中一覧のうち laptime_ms_approx 最小のラップを B に設定。
 * 詳細未取得のラップはタイム不明のため対象外(取得済みから選ぶ)。
 * 対象が無い場合はステータスに案内を出す。
 */
function reviewSelectBest() {
    const els = ensureReviewEls();
    let best = null;
    let bestMs = Infinity;
    Object.keys(reviewState.detailCache).forEach(function(file) {
        const meta = reviewState.detailCache[file].meta;
        const listMeta = reviewState.lapsByFile[file];
        if (!listMeta) {
            return;
        }
        if (!reviewMatchesFilter(listMeta, els)) {   // 日付・車種の絞り込み(#627)に合う周回だけ
            return;
        }
        const ms = meta.laptime_ms_approx;
        if (ms > 0 && ms < bestMs) {
            bestMs = ms;
            best = file;
        }
    });
    if (!best) {
        if (els.listStatus) {
            els.listStatus.textContent =
                'BEST基準: タイム既知のラップがありません(先にラップを開いてください)';
        }
        return;
    }
    reviewState.selB = best;
    if (reviewState.selA === best) {
        reviewState.selA = null;
    }
    reviewState.overlay = reviewState.overlay.filter(function(f) { return f !== best; });
    reviewRenderList();
    reviewUpdateComparison();
}

/* ================================================================
 *  比較・チャート (A-5)
 * ================================================================ */

// 系列色: A=比較対象(azure)/B=基準(green)。styles.css のトークンと同系の実値
// (uPlot は CSS 変数を解決しないため実値で持つ)
const REVIEW_SERIES_COLORS = {
    a: '#3D9BFF',
    aFill: 'rgba(61, 155, 255, 0.10)',
    b: '#1F9E57',
    delta: '#E8A13D',
    brakeA: '#E05252',
    brakeB: '#B36B3E'
};

/**
 * 距離グリッド[m]。telemetry-analysis.js の STEP が参照できればそれを使う
 * (同一グローバルスコープ・読み取りのみ。再宣言はしない)。
 * @returns {number}
 */
function reviewStepM() {
    return (typeof STEP === 'number' && STEP > 0) ? STEP : REVIEW_STEP_FALLBACK_M;
}

/**
 * APIサンプル列から距離・時間系列を構築する。
 * 距離: position x/z の弦長積算(REVIEW_DISCONTINUITY_M 超はテレポートとしてスキップ。
 *       telemetry-analysis.js updateDistanceIndex と同一規則)。
 * 時間: timestamp のクランプ付き累積経過秒(dt < REVIEW_TIME_GAP_S のみ加算。
 *       2026-07-16 設計訂正: current_laptime はゲーム内時刻進行のため使わない。
 *       v1/v2 共通で機能する)。
 * @param {Array} samples - /api/laps/{file} の samples
 * @returns {Object} {samples: resampleByDist互換の配列, cumDist}
 */
function reviewBuildSeries(samples) {
    const out = [];
    let cum = 0;
    let t = 0;
    let lastX = null;
    let lastZ = null;
    let prevTs = null;

    (samples || []).forEach(function(s) {
        // 時間軸
        if (s.timestamp) {
            const ts = Date.parse(s.timestamp);
            if (!isNaN(ts)) {
                if (prevTs !== null) {
                    const dt = (ts - prevTs) / 1000;
                    if (dt > 0 && dt < REVIEW_TIME_GAP_S) {
                        t += dt;
                    }
                }
                prevTs = ts;
            }
        }
        // 距離索引
        if (s.position_x != null && s.position_z != null) {
            if (lastX !== null) {
                const seg = Math.hypot(s.position_x - lastX, s.position_z - lastZ);
                if (seg <= REVIEW_DISCONTINUITY_M) {
                    cum += seg;
                }
            }
            lastX = s.position_x;
            lastZ = s.position_z;
        }
        out.push({
            dist: cum,
            t: t,
            speed: s.speed_kmh || 0,
            gear: s.gear || 0,
            throttle: s.throttle_pct || 0,
            brake: s.brake_pct || 0,
            x: s.position_x || 0,
            z: s.position_z || 0,
            aids: s.aids || 0           // 運転支援の作動ビット(TCS=1 / ASM=2 / ABS=4。#628)
        });
    });
    return { samples: out, cumDist: cum };
}

/**
 * 記録サンプルから、TCS / ABS が作動していた距離の区間を作る(#628)。
 * 作動中のサンプルから次のサンプルまでを 1 区間とし、連続する区間はつなぐ。
 * @returns {{tcs: Array<Array<number>>, abs: Array<Array<number>>}}
 */
function reviewAidRanges(samples) {
    const out = { tcs: [], abs: [] };
    const bits = { tcs: 1, abs: 4 };
    Object.keys(bits).forEach(function(key) {
        let cur = null;
        for (let i = 0; i < samples.length; i++) {
            const on = (samples[i].aids & bits[key]) !== 0;
            const d0 = samples[i].dist;
            const d1 = i + 1 < samples.length ? samples[i + 1].dist : d0;
            if (on) {
                if (cur && cur[1] >= d0) {
                    cur[1] = d1;
                } else {
                    cur = [d0, d1];
                    out[key].push(cur);
                }
            }
        }
    });
    return out;
}

/** 区間 [d0, d1] と重なる作動の長さ[m]。 */
function reviewAidOverlap(ranges, d0, d1) {
    let total = 0;
    (ranges || []).forEach(function(r) {
        total += Math.max(0, Math.min(r[1], d1) - Math.max(r[0], d0));
    });
    return total;
}

/** ペダル入力チャートに、A(上段)・B(下段)の TCS / ABS の作動区間を帯で描く(uPlot の draw フック。#628)。 */
function reviewDrawAidBands(u) {
    const bands = reviewState.aidBands;
    if (!bands || (!bands.a && !bands.b)) {
        return;
    }
    const dpr = window.devicePixelRatio || 1;
    const h = Math.round(REVIEW_AID_STRIP_PX * dpr);
    const bb = u.bbox;
    const ctx = u.ctx;
    ctx.save();
    ctx.beginPath();
    ctx.rect(bb.left, bb.top, bb.width, bb.height);
    ctx.clip();
    [['a', 0], ['b', 1]].forEach(function(row) {
        const r = bands[row[0]];
        if (!r) {
            return;
        }
        const y = bb.top + row[1] * (h + Math.round(dpr));
        ['tcs', 'abs'].forEach(function(key) {
            ctx.fillStyle = REVIEW_AID_COLORS[key];
            (r[key] || []).forEach(function(seg) {
                const x0 = u.valToPos(seg[0], 'x', true);
                const x1 = u.valToPos(seg[1], 'x', true);
                ctx.fillRect(Math.min(x0, x1), y, Math.max(1, Math.abs(x1 - x0)), h);
            });
        });
    });
    ctx.restore();
}

// 本体(res/raw、1周あたり数MB)を持ち続ける周回の上限(#599)。A/B + 重ね書き5本 + ばらつきの数周 + 余裕。
// 超えた分は本体だけ捨て、meta(一覧のタイム・BEST の候補に使う)は残す。再び必要になれば取り直す
const REVIEW_DETAIL_CACHE_MAX = 32;

/** file を「最近使った」に動かし、上限を超えた古い周回の本体を捨てる。 */
function reviewTouchDetail(file) {
    const lru = reviewState.detailLru;
    const i = lru.indexOf(file);
    if (i >= 0) {
        lru.splice(i, 1);
    }
    lru.push(file);
    while (lru.length > REVIEW_DETAIL_CACHE_MAX) {
        const old = lru.shift();
        const e = reviewState.detailCache[old];
        if (e && e.res !== undefined) {
            reviewState.detailCache[old] = { meta: e.meta };   // 参照中の古いオブジェクトは変えない(使い終われば回収される)
        }
    }
}

/**
 * 単一ラップの詳細を取得し、距離グリッドへリサンプルして返す(キャッシュ付き)。
 * @param {string} file
 * @returns {Promise<Object>} {meta, res} res=resampleByDistの戻り値+totalDist
 */
function reviewFetchDetail(file) {
    const hit = reviewState.detailCache[file];
    if (hit && hit.res !== undefined) {
        reviewTouchDetail(file);
        return Promise.resolve(hit);
    }
    const els = ensureReviewEls();
    if (els.listStatus) {
        els.listStatus.textContent = file + ' を読込中…';
    }
    return fetch('/api/laps/' + encodeURIComponent(file) + '?every=' + REVIEW_FETCH_EVERY +
                 '&fields=' + REVIEW_FETCH_FIELDS)
        .then(function(res) {
            if (!res.ok) {
                throw new Error('HTTP ' + res.status);
            }
            return res.json();
        })
        .then(function(body) {
            const series = reviewBuildSeries(body.samples);
            let resampled = null;
            if (typeof resampleByDist === 'function') {
                resampled = resampleByDist(series.samples, reviewStepM());
                resampled.totalDist = series.cumDist;
            }
            // raw: 距離グリッドへ間引く前の記録サンプル(約10Hz)。分布(CHANNEL PLOTS のヒストグラム)用
            // aids: TCS / ABS の作動区間 [距離の始点, 終点] の一覧(#628。チャートの帯と区間レポートに使う)
            const entry = { meta: body.meta, res: resampled, raw: series.samples, aids: reviewAidRanges(series.samples) };
            reviewState.detailCache[file] = entry;
            reviewTouchDetail(file);
            if (els.listStatus) {
                els.listStatus.textContent = '';
            }
            // 一覧にタイムを反映(取得済みラップのみタイム列が出る)
            reviewRenderList();
            return entry;
        });
}

/**
 * チャートの上に、区間(区間レポートの20等分)の境界と、強調中の区間の帯を描く(#565)。
 * 境界は薄い縦線、強調は薄い白の帯(TRACK MAP・区間レポートの行ホバーと連動)。
 * x 軸は距離[m](グリッド index × REVIEW の距離グリッド)。データ・系列は変更しない。
 * @param {Object} u - uPlot インスタンス
 */
function reviewDrawSegmentMarks(u) {
    const m = reviewState.segMarks;
    if (!m || (!m.bounds && !m.band)) {
        return;
    }
    const step = reviewStepM();
    const bb = u.bbox;
    const ctx = u.ctx;
    ctx.save();
    ctx.beginPath();
    ctx.rect(bb.left, bb.top, bb.width, bb.height);
    ctx.clip();
    if (m.band) {
        const x0 = u.valToPos(m.band[0] * step, 'x', true);
        const x1 = u.valToPos(m.band[1] * step, 'x', true);
        ctx.fillStyle = 'rgba(255, 255, 255, 0.12)';
        ctx.fillRect(Math.min(x0, x1), bb.top, Math.abs(x1 - x0), bb.height);
    }
    if (m.bounds) {
        ctx.strokeStyle = 'rgba(255, 255, 255, 0.14)';
        ctx.lineWidth = Math.max(1, Math.round(window.devicePixelRatio || 1));
        m.bounds.forEach(function(i) {
            const x = Math.round(u.valToPos(i * step, 'x', true));
            ctx.beginPath();
            ctx.moveTo(x, bb.top);
            ctx.lineTo(x, bb.top + bb.height);
            ctx.stroke();
        });
    }
    ctx.restore();
}

function reviewRedrawSegmentMarks() {
    const ch = reviewState.charts;
    if (!ch) {
        return;
    }
    [ch.speed, ch.delta, ch.inputs].forEach(function(c) {
        if (c) {
            c.redraw(false);
        }
    });
}

/**
 * 区間の境界を設定する(segment-report.js から。A/B が比較可能なときだけ。null で解除)。
 * @param {Array<number>|null} indices - 距離グリッド index の配列(区間の両端。21個)
 */
function reviewSetSegmentBounds(indices) {
    reviewState.segMarks.bounds = indices && indices.length ? indices.slice() : null;
    reviewRedrawSegmentMarks();
}

/**
 * 強調する区間 [i0, i1](距離グリッド index)を設定する(track-map.js の tmHighlightRange から。
 * i0 < 0 で解除)。区間レポート・コーナー別レポートの行ホバーと、地図・チャートを連動させる。
 */
function reviewSetSegmentBand(i0, i1) {
    reviewState.segMarks.band = (i0 >= 0 && i1 >= i0) ? [i0, i1] : null;
    reviewRedrawSegmentMarks();
}

/**
 * uPlot インスタンス3個を初回のみ生成する(charts.js initAnalysisCharts と同じ作法)。
 */
function reviewEnsureCharts() {
    if (reviewState.charts || typeof uPlot !== 'function') {
        return reviewState.charts;
    }
    const se = document.getElementById('review-speed-chart');
    const de = document.getElementById('review-delta-chart');
    const ie = document.getElementById('review-inputs-chart');
    if (!se || !de || !ie) {
        return null;
    }

    const base = {
        width: 400,
        height: 140,
        pxAlign: 0,
        pxSnap: true,
        scales: { x: { time: false }, y: { auto: true } },
        axes: [{ show: false }, { show: false }],
        cursor: { show: false },
        legend: { show: false },
        padding: [0, 0, 0, 0],
        points: { show: false }
    };
    const C = REVIEW_SERIES_COLORS;

    // 重ね書き(#554)の系列。未使用の枠は常に null データで持ち、系列の追加・削除はしない
    const ovSpeed = [];
    const ovInputs = [];
    const ovSpeedData = [];
    const ovInputsData = [];
    REVIEW_OVERLAY_COLORS.forEach(function(color) {
        ovSpeed.push({ stroke: color, width: 1 });
        ovInputs.push({ stroke: color, width: 1 });                    // スロットル 実線
        ovInputs.push({ stroke: color, width: 1, dash: [2, 3] });      // ブレーキ 点線
        ovSpeedData.push([null]);
        ovInputsData.push([null], [null]);
    });

    try {
        const charts = {
            speed: new uPlot(Object.assign({}, base, {
                hooks: { draw: [reviewDrawSegmentMarks] },     // #565: 区間の境界と、強調中の区間の帯
                series: [
                    {},
                    { stroke: C.a, width: 1.5, fill: C.aFill },        // A 実線
                    { stroke: C.b, width: 1.25, dash: [4, 3] }          // B 破線
                ].concat(ovSpeed)
            }), [[0], [null], [null]].concat(ovSpeedData), se),
            delta: new uPlot(Object.assign({}, base, {
                hooks: { draw: [reviewDrawSegmentMarks] },     // #565: 区間の境界と、強調中の区間の帯
                series: [{}, { stroke: C.delta, width: 1.25 }]
            }), [[0], [null]], de),
            inputs: new uPlot(Object.assign({}, base, {
                hooks: { draw: [reviewDrawSegmentMarks, reviewDrawAidBands] },   // #565 区間の境界 / #628 作動の帯
                scales: { x: { time: false }, y: { auto: false, range: [0, 100] } },
                series: [
                    {},
                    { stroke: C.a, width: 1.25 },                        // A throttle
                    { stroke: C.brakeA, width: 1.25 },                   // A brake
                    { stroke: C.b, width: 1, dash: [4, 3] },             // B throttle
                    { stroke: C.brakeB, width: 1, dash: [4, 3] }         // B brake
                ].concat(ovInputs)
            }), [[0], [null], [null], [null], [null]].concat(ovInputsData), ie)
        };

        // コンテナ追随リサイズ(charts.js setupAnalysisChartResize と同じ作法)
        [[se, charts.speed], [de, charts.delta], [ie, charts.inputs]].forEach(function(pair) {
            const el = pair[0];
            const chart = pair[1];
            const applySize = function() {
                const rect = el.getBoundingClientRect();
                if (rect.width > 0 && rect.height > 0) {
                    chart.setSize({ width: rect.width, height: rect.height });
                }
            };
            new ResizeObserver(applySize).observe(el);
            applySize();
        });

        reviewState.charts = charts;
    } catch (e) {
        console.error('[REVIEW_CHART]', e);
        reviewState.charts = null;
    }
    return reviewState.charts;
}

/**
 * 取得済み A/B の系列から3チャートを描画する。
 * @param {Object|null} a - reviewFetchDetail の戻り(比較対象)
 * @param {Object|null} b - 同(基準)
 * @param {Array} [ovs] - 重ね書き(#554) [{slot, entry}]。slot は色・系列の枠(0〜REVIEW_OVERLAY_MAX-1)
 */
function reviewRenderCharts(a, b, ovs) {
    ovs = ovs || [];
    reviewState.aidBands = { a: a ? a.aids : null, b: b ? b.aids : null };   // #628
    const charts = reviewEnsureCharts();
    if (!charts) {
        return;
    }
    const step = reviewStepM();
    const ra = a && a.res;
    const rb = b && b.res;
    const na = ra ? ra.dist.length : 0;
    const nb = rb ? rb.dist.length : 0;
    let N = Math.max(na, nb, 1);
    ovs.forEach(function(o) {
        N = Math.max(N, o.entry.res.dist.length);
    });

    const xs = new Array(N);
    const speedA = new Array(N);
    const speedB = new Array(N);
    const delta = new Array(N);
    const thrA = new Array(N);
    const brkA = new Array(N);
    const thrB = new Array(N);
    const brkB = new Array(N);

    for (let k = 0; k < N; k++) {
        xs[k] = k * step;
        speedA[k] = (ra && k < na) ? ra.speed[k] : null;
        speedB[k] = (rb && k < nb) ? rb.speed[k] : null;
        thrA[k] = (ra && k < na) ? ra.throttle[k] : null;
        brkA[k] = (ra && k < na) ? ra.brake[k] : null;
        thrB[k] = (rb && k < nb) ? rb.throttle[k] : null;
        brkB[k] = (rb && k < nb) ? rb.brake[k] : null;
        delta[k] = (ra && rb && k < na && k < nb)
            ? ra.time[k] - rb.time[k]
            : null;
    }

    // 重ね書き: 枠ごとに速度・スロットル・ブレーキ(未使用の枠は null 列)
    const ovSpeed = [];
    const ovInputs = [];
    for (let slot = 0; slot < REVIEW_OVERLAY_MAX; slot++) {
        const o = ovs.filter(function(x) { return x.slot === slot; })[0];
        const r = o ? o.entry.res : null;
        const n = r ? r.dist.length : 0;
        const col = function(arr) {
            const out = new Array(N);
            for (let k = 0; k < N; k++) {
                out[k] = (r && k < n) ? arr[k] : null;
            }
            return out;
        };
        ovSpeed.push(col(r ? r.speed : null));
        ovInputs.push(col(r ? r.throttle : null));
        ovInputs.push(col(r ? r.brake : null));
    }

    try {
        charts.speed.setData([xs, speedA, speedB].concat(ovSpeed));
        charts.delta.setData([xs, delta]);
        charts.inputs.setData([xs, thrA, brkA, thrB, brkB].concat(ovInputs));
    } catch (e) {
        // 描画失敗は握りつぶす(他機能へ波及させない。charts.js と同じ方針)
    }
}

/**
 * A/B の比較確定データを、REVIEW 追加ビュー(#552: トラックマップ・理論ベスト・区間レポート・ラップ推移)へ渡す。
 * 各モジュールは未読込でも動作するよう typeof で守る(race-metrics.js のフックと同作法)。
 * 選択解除時は (null, null) で呼び、各ビューを初期表示へ戻す。
 * @param {Object|null} a
 * @param {Object|null} b
 */
function reviewNotifyExtras(a, b, extras) {
    if (typeof tmOnReviewCompare === 'function') tmOnReviewCompare(a, b);
    // 理論ベストだけは、重ね書きで描いている周回(比較可能と判定済み)も合成に使う(#554 の残課題)
    if (typeof tbOnReviewCompare === 'function') tbOnReviewCompare(a, b, extras);
    if (typeof srOnReviewCompare === 'function') srOnReviewCompare(a, b);
    if (typeof ltOnReviewCompare === 'function') ltOnReviewCompare(a, b);
    if (typeof crOnReviewCompare === 'function') crOnReviewCompare(a, b);
    if (typeof cpOnReviewCompare === 'function') cpOnReviewCompare(a, b);
}

/**
 * 走行距離の差がこの割合を超える A/B は、距離で区間を対応づけられないため比較しない(#552)。
 * 同一コースの周回は通常 1% 未満。理論ベスト・区間レポート・ラップ推移が共有する。
 */
const REVIEW_DIST_TOLERANCE = 0.03;

/**
 * 詳細(entry)のコース識別子。コース情報が無い(旧形式・CSVインポート等)場合は null。
 * @param {Object|null} entry - {meta, res}
 * @returns {string|null}
 */
function reviewCourseId(entry) {
    const c = entry && entry.meta && entry.meta.course;
    return c ? (c.id || c.name_ja || c.name_en || null) : null;
}

/**
 * A/B が「同一コースで、走行距離が近く、距離で区間を対応づけられる」組かを判定する。
 * コース情報が片方でも無い場合は「同一と確認できない」として不可とする
 * (旧形式・インポートのラップで別コースを誤って合成しないため。#552 のレビュー指摘)。
 * @returns {{ok: boolean, reason: string, da: number, db: number}}
 *   reason: '' | 'no-data' | 'course-unknown' | 'course-diff' | 'dist-diff'
 */
function reviewComparable(a, b) {
    const da = a && a.res ? a.res.totalDist : 0;
    const db = b && b.res ? b.res.totalDist : 0;
    if (!a || !b || !a.res || !b.res) {
        return { ok: false, reason: 'no-data', da: da, db: db };
    }
    const ca = reviewCourseId(a);
    const cb = reviewCourseId(b);
    if (!ca || !cb) {
        return { ok: false, reason: 'course-unknown', da: da, db: db };
    }
    if (ca !== cb) {
        return { ok: false, reason: 'course-diff', da: da, db: db };
    }
    if (da && db && Math.abs(da - db) / Math.max(da, db) > REVIEW_DIST_TOLERANCE) {
        return { ok: false, reason: 'dist-diff', da: da, db: db };
    }
    return { ok: true, reason: '', da: da, db: db };
}

/**
 * 重ね書きの各ラップを、基準(B→A→最初の重ね書き)と比較可能か判定して、描画対象と凡例項目に分ける(#554)。
 * 判定は A/B と同じ reviewComparable(同一コース・走行距離 ±REVIEW_DIST_TOLERANCE)。
 * 基準と比較できない・取得できないラップは描かず、凡例に理由つきで残す(黙って消さない)。
 * @returns {{drawn: Array, items: Array}} drawn=[{slot, entry}], items=[{file, slot, entry, reason}]
 */
function reviewResolveOverlays(a, b, files, entries) {
    let ref = b || a || null;
    const items = [];
    const drawn = [];
    files.forEach(function(file, slot) {
        const entry = entries[slot];
        let reason = '';
        if (!entry || !entry.res) {
            reason = 'fetch';
        } else if (!ref) {
            ref = entry;            // A/B が無ければ、最初に取得できた重ね書きを基準にする
        } else if (ref !== entry) {
            const cmp = reviewComparable(ref, entry);
            reason = cmp.ok ? '' : cmp.reason;
        }
        items.push({ file: file, slot: slot, entry: entry, reason: reason });
        if (!reason) {
            drawn.push({ slot: slot, entry: entry });
        }
    });
    return { drawn: drawn, items: items };
}

/** 凡例から出す、描けなかった理由の文言 */
const REVIEW_OVERLAY_REASON_TEXT = {
    'fetch': '取得できません',
    'course-unknown': 'コース不明',
    'course-diff': '別コース',
    'dist-diff': '走行距離が異なる',
    'no-data': 'データなし'
};

/**
 * 重ね書き凡例(色チップ+ファイル名+タイム、×で解除)を描画する。空なら非表示。
 * @param {Array} items - reviewResolveOverlays の items
 */
function reviewRenderOverlayLegend(items) {
    const box = ensureReviewEls().ovLegend;
    if (!box) {
        return;
    }
    box.textContent = '';
    box.hidden = !items.length;
    items.forEach(function(it) {
        const chip = document.createElement('span');
        chip.className = 'review-ov-chip' + (it.reason ? ' excluded' : '');
        chip.style.setProperty('--ov-color', REVIEW_OVERLAY_COLORS[it.slot]);
        const lt = it.entry && it.entry.meta && it.entry.meta.laptime_ms_approx;
        chip.textContent = (it.slot + 1) + ' ' + it.file.slice(0, 19) +
            (lt && typeof formatLapTime === 'function' ? ' (' + formatLapTime(lt) + ')' : '') +
            (it.reason ? ' — 除外: ' + REVIEW_OVERLAY_REASON_TEXT[it.reason] : '');
        const x = document.createElement('button');
        x.type = 'button';
        x.className = 'review-ov-remove';
        x.textContent = '×';
        x.title = '重ね書きから外す';
        x.addEventListener('click', function() {
            reviewToggleOverlay(it.file);
        });
        chip.appendChild(x);
        box.appendChild(chip);
    });
}

/**
 * サマリのコース名をクリックして、走行軌跡から見つけたレイアウト(layout_N)に名前を付けられるようにする。
 * 旧来のコース名(索引に無い記録)には付けられない。
 */
function reviewBindCourseRename(el, course) {
    const m = course && /^layout_(\d+)$/.exec(course.id || '');
    el.classList.toggle('review-course-editable', !!m);
    if (!m) {
        el.onclick = el.onkeydown = null;
        ['role', 'tabindex', 'title'].forEach(function(a) { el.removeAttribute(a); });
        return;
    }
    el.setAttribute('role', 'button');
    el.setAttribute('tabindex', '0');
    el.setAttribute('title', 'クリックしてコース名を付ける');
    el.onclick = function() { reviewRenameCourse(m[1], course); };
    el.onkeydown = function(ev) {
        if (ev.key === 'Enter' || ev.key === ' ') {
            ev.preventDefault();
            el.onclick();
        }
    };
}

async function reviewRenameCourse(layoutId, course) {
    const name = window.prompt('コース名(空にすると既定の名前に戻ります)', course.name_ja || '');
    if (name === null) {
        return;
    }
    try {
        const res = await fetch('/api/layouts/' + layoutId, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name: name })
        });
        if (!res.ok) {
            throw new Error((await res.json()).error || 'HTTP ' + res.status);
        }
        const list = (await (await fetch('/api/layouts')).json()).layouts;
        const hit = list.filter(function(l) { return String(l.id) === layoutId; })[0];
        const shown = hit ? hit.display_name : name;
        Object.keys(reviewState.detailCache).forEach(function(file) {
            const c = reviewState.detailCache[file].meta.course;
            if (c && c.id === course.id) {
                c.name_ja = c.name_en = shown;
            }
        });
        reviewUpdateComparison();
    } catch (err) {
        window.alert('コース名を変更できません: ' + err.message);
    }
}

/**
 * 選択(A/B)の変化に応じて詳細取得→サマリ・チャートを更新する。
 * 取得は非同期のため、更新途中に選択が変わった場合は古い結果を破棄する
 * (compareToken による世代ガード)。
 */
function reviewUpdateComparison() {
    const els = ensureReviewEls();
    const selA = reviewState.selA;
    const selB = reviewState.selB;
    const token = (reviewState._compareToken = (reviewState._compareToken || 0) + 1);

    const label = function(file) {
        if (!file) {
            return '未選択';
        }
        const cached = reviewState.detailCache[file];
        const lt = cached && cached.meta.laptime_ms_approx;
        return file.slice(0, 19) +
            (lt && typeof formatLapTime === 'function' ? ' (' + formatLapTime(lt) + ')' : '');
    };
    if (els.sumA) {
        els.sumA.textContent = 'A: ' + label(selA);
    }
    if (els.sumB) {
        els.sumB.textContent = 'B: ' + label(selB);
    }

    const overlayFiles = reviewState.overlay.slice();

    if (!selA && !selB && !overlayFiles.length) {
        if (els.sumDelta) {
            els.sumDelta.textContent = 'Δ: --';
        }
        if (els.sumCourse) {
            reviewBindCourseRename(els.sumCourse, null);
            els.sumCourse.textContent = 'コース: --';
        }
        reviewRenderOverlayLegend([]);
        reviewRenderCharts(null, null, []);
        // RACE METRICS も初期表示へ戻す(選択を全て外したときに、古い値が残らないように)
        if (typeof rmOnReviewCompare === 'function') rmOnReviewCompare(null, null);
        reviewNotifyExtras(null, null);
        return;
    }

    Promise.all([
        selA ? reviewFetchDetail(selA) : Promise.resolve(null),
        selB ? reviewFetchDetail(selB) : Promise.resolve(null),
        // 重ね書きの取得失敗は A/B の比較を止めない(該当ラップだけ「取得不可」として外す)
        Promise.all(overlayFiles.map(function(f) {
            return reviewFetchDetail(f).catch(function() { return null; });
        }))
    ]).then(function(triple) {
        if (token !== reviewState._compareToken) {
            return; // 選択が変わった後の古い応答は捨てる
        }
        const a = triple[0];
        const b = triple[1];

        // サマリ(タイム確定後にラベルを引き直す)
        if (els.sumA) {
            els.sumA.textContent = 'A: ' + label(selA);
        }
        if (els.sumB) {
            els.sumB.textContent = 'B: ' + label(selB);
        }
        if (els.sumDelta) {
            const la = a && a.meta.laptime_ms_approx;
            const lb = b && b.meta.laptime_ms_approx;
            els.sumDelta.textContent = (la && lb)
                ? 'Δ: ' + ((la - lb) / 1000 >= 0 ? '+' : '') + ((la - lb) / 1000).toFixed(2) + 's'
                : 'Δ: --';
        }
        if (els.sumCourse) {
            const course = (a && a.meta.course) || (b && b.meta.course);
            els.sumCourse.textContent = 'コース: ' +
                (course ? (course.name_ja || course.name_en || course.id || '--') : '--');
            reviewBindCourseRename(els.sumCourse, course);
        }

        const ovs = reviewResolveOverlays(a, b, overlayFiles, triple[2]);
        reviewRenderOverlayLegend(ovs.items);
        reviewRenderCharts(a, b, ovs.drawn);
        // 実レース由来メトリクス P1 (#145): 比較確定データを race-metrics.js へ(唯一のフック)
        if (typeof rmOnReviewCompare === 'function') rmOnReviewCompare(a, b);
        reviewNotifyExtras(a, b, ovs.drawn.map(function(o) { return o.entry; }));
    }).catch(function(err) {
        if (token !== reviewState._compareToken) {
            return;
        }
        if (els.listStatus) {
            els.listStatus.textContent = 'ラップを取得できません (' + err.message + ')';
        }
    });
}

/* ================================================================
 *  自己初期化
 * ================================================================ */
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initReviewView);
} else {
    initReviewView();
}
