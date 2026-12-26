/**
 * Unit tests for Bellhop's pure DOM rendering & accessibility helpers (`render.js`).
 */
import assert from "node:assert/strict";
import test from "node:test";

import { FakeDocument, FakeElement } from "./_dom_stub.mjs";
import {
  createClipboardCopyHelper,
  getVisibleFocusable,
  readTimelineStickyColWidthPx,
  renderCardHtml,
  renderCardsSectionsHtml,
  renderCategoriesHtml,
  renderLogoHtml,
  renderMissingCardHtml,
  renderPlayerGuideListHtml,
  renderProgramChannelIdentHtml,
  renderProgramDetailBodyHtml,
  renderProgramDetailInto,
  renderTimelineViewDom,
  resetPasswordFieldToggles,
  restoreFocus,
  setPasswordFieldVisibility,
  syncRenderedLogoThemes,
  togglePasswordFieldVisibility,
  trapFocusInContainer,
  updateLiveProgressInPlace,
} from "../../src/bellhop/web/static/render.js";

function withGlobals(doc, extraWindow, fn) {
  const prevDoc = globalThis.document;
  const prevWin = globalThis.window;
  globalThis.document = doc;
  globalThis.window = extraWindow;
  try {
    return fn();
  } finally {
    globalThis.document = prevDoc;
    globalThis.window = prevWin;
  }
}

function makeChannel(overrides = {}) {
  return {
    chno: 1108,
    sd_chno: 108,
    name: "RDS",
    callsign: "RDS",
    category_id: "2",
    category_name: "Sports",
    logo: "https://example.com/rds.png",
    quality_tier: "fhd",
    epg_id: "rds.ca",
    stream_url: "/api/stream/1108.ts",
    hls_url: "/api/hls/1108/index.m3u8",
    now_playing: null,
    up_next: null,
    schedule: [],
    ...overrides,
  };
}

test("getVisibleFocusable, trapFocusInContainer, and restoreFocus enforce modal focus", () => {
  const doc = new FakeDocument();
  const modal = doc.createElement("div");
  const hiddenWrap = doc.createElement("div");
  hiddenWrap.hidden = true;

  const btnFirst = doc.createElement("button");
  btnFirst.id = "btn-first";
  const btnHidden = doc.createElement("button");
  btnHidden.hidden = true;
  const btnNestedHidden = doc.createElement("button");
  hiddenWrap.appendChild(btnNestedHidden);
  const btnDisabled = doc.createElement("button");
  btnDisabled.disabled = true;
  const btnUnfocusable = doc.createElement("button");
  btnUnfocusable.setAttribute("tabindex", "-1");
  const inputHiddenTab = doc.createElement("input");
  inputHiddenTab.setAttribute("tabindex", "-1");
  const inputVisible = doc.createElement("input");
  inputVisible.id = "inp-visible";
  const btnLast = doc.createElement("button");
  btnLast.id = "btn-last";

  for (const child of [
    btnFirst,
    btnHidden,
    hiddenWrap,
    btnDisabled,
    btnUnfocusable,
    inputHiddenTab,
    inputVisible,
    btnLast,
  ]) {
    modal.appendChild(child);
  }
  doc.body.appendChild(modal);

  withGlobals(doc, {}, () => {
    const visible = getVisibleFocusable(modal);
    assert.deepEqual(
      visible.map((el) => el.id),
      ["btn-first", "inp-visible", "btn-last"],
    );

    // Non-Tab key is ignored.
    let prevented = false;
    trapFocusInContainer(modal, {
      key: "Enter",
      shiftKey: false,
      preventDefault() {
        prevented = true;
      },
    });
    assert.equal(prevented, false);

    // Shift+Tab on first focusable wraps to last.
    doc.activeElement = btnFirst;
    trapFocusInContainer(modal, {
      key: "Tab",
      shiftKey: true,
      preventDefault() {
        prevented = true;
      },
    });
    assert.equal(prevented, true);
    assert.equal(doc.activeElement, btnLast);

    // Forward Tab on last focusable wraps to first.
    prevented = false;
    doc.activeElement = btnLast;
    trapFocusInContainer(modal, {
      key: "Tab",
      shiftKey: false,
      preventDefault() {
        prevented = true;
      },
    });
    assert.equal(prevented, true);
    assert.equal(doc.activeElement, btnFirst);

    // Forward Tab on middle focusable is not intercepted.
    prevented = false;
    doc.activeElement = inputVisible;
    trapFocusInContainer(modal, {
      key: "Tab",
      shiftKey: false,
      preventDefault() {
        prevented = true;
      },
    });
    assert.equal(prevented, false);

    // Empty focusable container prevents Tab escape.
    const emptyBox = doc.createElement("div");
    doc.body.appendChild(emptyBox);
    trapFocusInContainer(emptyBox, {
      key: "Tab",
      shiftKey: false,
      preventDefault() {
        prevented = true;
      },
    });
    assert.equal(prevented, true);

    // restoreFocus prefers connected & visible saved target, else fallback.
    restoreFocus(inputVisible, btnFirst);
    assert.equal(doc.activeElement, inputVisible);
    restoreFocus(btnNestedHidden, btnFirst);
    assert.equal(doc.activeElement, btnFirst);
    const detached = new FakeElement("button", doc);
    restoreFocus(detached, btnHidden);
    assert.equal(doc.activeElement, btnFirst);
  });
});

test("readTimelineStickyColWidthPx reads CSS custom property with safe fallback", () => {
  const doc = new FakeDocument();
  withGlobals(
    doc,
    {
      getComputedStyle: () => ({
        getPropertyValue: (prop) => (prop === "--tl-col-width" ? "312px" : ""),
      }),
    },
    () => {
      assert.equal(readTimelineStickyColWidthPx(), 312);
    },
  );

  withGlobals(
    doc,
    {
      getComputedStyle: () => ({
        getPropertyValue: () => "invalid",
      }),
    },
    () => {
      assert.equal(readTimelineStickyColWidthPx(), 255);
    },
  );

  withGlobals(
    doc,
    {
      getComputedStyle: () => {
        throw new Error("no style");
      },
    },
    () => {
      assert.equal(readTimelineStickyColWidthPx(), 255);
    },
  );
});

test("renderLogoHtml, renderCategoriesHtml, renderCardHtml, and renderCardsSectionsHtml escape XSS cleanly", () => {
  const doc = new FakeDocument();
  const logoImg = renderLogoHtml(
    makeChannel({
      name: 'RDS <"Live">',
      callsign: "RDS",
      logo: 'https://img.example/rds.png?a=1&b="2"',
    }),
  );
  assert.ok(logoImg.includes("<img "));
  assert.ok(logoImg.includes("&quot;"));
  assert.ok(logoImg.includes('data-logo-fallback="R"'));

  const logoFallback = renderLogoHtml(
    makeChannel({ logo: "", callsign: "", name: "CTV News" }),
  );
  assert.equal(logoFallback, '<span class="logo-fallback">CN</span>');

  const catsHtml = renderCategoriesHtml([
    {
      category_id: "all",
      category_name: "All & <More>",
      badge: "2",
      countClass: "cat-count",
      isActive: true,
      isEmpty: false,
    },
    {
      category_id: "9",
      category_name: "Movies",
      badge: "0/3",
      countClass: "cat-count is-zero",
      isActive: false,
      isEmpty: true,
    },
  ]);
  assert.ok(catsHtml.includes("cat-item active"));
  assert.ok(catsHtml.includes("cat-item  is-empty"));
  assert.ok(catsHtml.includes("All &amp; &lt;More&gt;"));

  const nowTs = 1_764_000_000;
  const liveCard = renderCardHtml(
    makeChannel({
      name: "<script>XSS</script>",
      quality_tier: "4k",
      now_playing: {
        title: "Hockey & <Goals>",
        description: 'Live "Final" match',
        start_timestamp: nowTs - 600,
        stop_timestamp: nowTs + 1200,
        progress_pct: 33.3,
      },
      up_next: {
        title: "Postgame",
        start_timestamp: nowTs + 1200,
        stop_timestamp: nowTs + 3600,
      },
    }),
    "UTC",
  );
  assert.ok(!liveCard.includes("<script>XSS</script>"));
  assert.ok(liveCard.includes("&lt;script&gt;XSS&lt;/script&gt;"));
  assert.ok(liveCard.includes("q-4k"));
  assert.ok(liveCard.includes("width:33.3%"));
  assert.ok(liveCard.includes("Hockey &amp; &lt;Goals&gt;"));
  assert.ok(liveCard.includes("Live &quot;Final&quot; match"));
  assert.ok(liveCard.includes("Postgame"));

  const upcomingOnlyCard = renderCardHtml(
    makeChannel({
      callsign: "",
      quality_tier: "unknown",
      now_playing: null,
      up_next: {
        title: "Late Show",
        start_timestamp: nowTs + 600,
        stop_timestamp: nowTs + 2400,
      },
    }),
    "UTC",
  );
  assert.ok(upcomingOnlyCard.includes("Upcoming "));
  assert.ok(upcomingOnlyCard.includes("Late Show"));
  assert.ok(!upcomingOnlyCard.includes("quality-badge"));

  const emptyEpgCard = renderCardHtml(
    makeChannel({ now_playing: null, up_next: null }),
    "UTC",
  );
  assert.ok(emptyEpgCard.includes("Live stream ready"));

  const sectionsHtml = renderCardsSectionsHtml(
    [
      {
        category_id: "2",
        category_name: "Sports",
        channels: [makeChannel()],
      },
      {
        category_id: "3",
        category_name: "News",
        channels: [
          makeChannel({ chno: 1101, name: "RDI" }),
          makeChannel({ chno: 1102, name: "LCN" }),
        ],
      },
    ],
    "UTC",
  );
  assert.ok(sectionsHtml.includes("1 channel</span>"));
  assert.ok(sectionsHtml.includes("2 channels</span>"));

  const flatCardsHtml = renderCardsSectionsHtml(
    [
      {
        category_id: "distinct",
        category_name: "",
        channels: [makeChannel({ chno: 1101 }), makeChannel({ chno: 1108 })],
      },
    ],
    "UTC",
    undefined,
    { hideHeaders: true },
  );
  assert.ok(!flatCardsHtml.includes("section-header"));
  assert.equal(
    (flatCardsHtml.match(/channel-card/g) || []).length,
    2,
  );

  // Silence unused import lint mentally if any
  assert.ok(doc instanceof FakeDocument);
});

test("renderTimelineViewDom and updateLiveProgressInPlace render grid & update positions in place", () => {
  const doc = new FakeDocument();
  const elTimelineView = doc.createElement("div");
  elTimelineView.scrollLeft = 42;
  elTimelineView.scrollTop = 18;
  const elTimelineHeader = doc.createElement("div");
  const elTimelineBody = doc.createElement("div");
  const elCardsView = doc.createElement("div");
  doc.body.appendChild(elTimelineView);
  elTimelineView.appendChild(elTimelineHeader);
  elTimelineView.appendChild(elTimelineBody);
  doc.body.appendChild(elCardsView);

  const nowSec = 1_764_001_200;
  const chWithSchedule = makeChannel({
    chno: 1108,
    name: "RDS",
    now_playing: {
      title: "Hockey",
      start_timestamp: nowSec - 600,
      stop_timestamp: nowSec + 1200,
      progress_pct: 40.0,
    },
    schedule: [
      {
        title: "Old Show",
        start_timestamp: nowSec - 7200,
        stop_timestamp: nowSec - 3600,
      },
      {
        title: "Hockey",
        description: "Period 2",
        start_timestamp: nowSec - 600,
        stop_timestamp: nowSec + 1200,
      },
      {
        title: "Sports 30",
        start_timestamp: nowSec + 1200,
        stop_timestamp: nowSec + 7200,
      },
    ],
  });
  const chEmpty = makeChannel({
    chno: 1109,
    name: "RDS Info",
    callsign: "",
    quality_tier: "unknown",
    schedule: [],
  });

  withGlobals(
    doc,
    {
      getComputedStyle: () => ({
        getPropertyValue: () => "260px",
      }),
    },
    () => {
      renderTimelineViewDom({
        elTimelineView,
        elTimelineHeader,
        elTimelineBody,
        groups: [
          {
            category_id: "2",
            category_name: "Sports",
            channels: [chWithSchedule, chEmpty],
          },
        ],
        timezone: "UTC",
        timelineOffsetSec: 0,
        nowSec,
      });

      assert.equal(elTimelineView.scrollLeft, 42);
      assert.equal(elTimelineView.scrollTop, 18);
      assert.ok(elTimelineHeader.innerHTML.includes("tl-now-badge"));
      assert.ok(elTimelineBody.innerHTML.includes("tl-empty-hint"));
      assert.ok(elTimelineBody.innerHTML.includes("LIVE</div>"));
      assert.ok(elTimelineBody.innerHTML.includes("Period 2"));
      assert.ok(!elTimelineBody.innerHTML.includes("Old Show"));
      const progs = elTimelineBody.querySelectorAll(".tl-prog");
      assert.equal(progs.length, 2);
      assert.equal(progs[0].dataset.progIdx, "1");
      assert.equal(progs[0].getAttribute("aria-haspopup"), "dialog");
      assert.equal(progs[1].dataset.progIdx, "2");
      for (const tr of elTimelineBody.querySelectorAll(".tl-track")) {
        assert.equal(tr.dataset.chno, undefined);
      }
      const emptyHint = elTimelineBody.querySelector(".tl-empty-hint");
      assert.equal(emptyHint.dataset.chno, undefined);
      assert.equal(emptyHint.getAttribute("tabindex"), null);

      // Advance in place in grid mode -> moves NOW indicators without rebuilding DOM.
      const beforeBadgeLeft = elTimelineHeader.querySelector(".tl-now-badge").style.left;
      updateLiveProgressInPlace({
        viewMode: "grid",
        elCardsView,
        elTimelineHeader,
        elTimelineBody,
        channels: [chWithSchedule, chEmpty],
        timelineOffsetSec: 0,
        nowSec: nowSec + 300,
      });
      const afterBadgeLeft = elTimelineHeader.querySelector(".tl-now-badge").style.left;
      assert.notEqual(afterBadgeLeft, beforeBadgeLeft);
      assert.ok(
        parseFloat(elTimelineBody.querySelector(":scope > .tl-now-line").style.left) >
          260,
      );

      // Update in-place in cards mode -> updates .progress-fill width.
      elCardsView.innerHTML = renderCardsSectionsHtml(
        [{ category_id: "2", category_name: "Sports", channels: [chWithSchedule] }],
        "UTC",
      );
      chWithSchedule.now_playing.progress_pct = 75.5;
      updateLiveProgressInPlace({
        viewMode: "cards",
        elCardsView,
        elTimelineHeader,
        elTimelineBody,
        channels: [chWithSchedule],
        timelineOffsetSec: 0,
        nowSec: nowSec + 600,
      });
      assert.equal(
        elCardsView.querySelector('.channel-card[data-chno="1108"] .progress-fill').style.width,
        "75.5%",
      );

      // Large positive shift hides NOW line cleanly.
      renderTimelineViewDom({
        elTimelineView,
        elTimelineHeader,
        elTimelineBody,
        groups: [{ category_id: "2", category_name: "Sports", channels: [chEmpty] }],
        timezone: "UTC",
        timelineOffsetSec: 8 * 3600,
        nowSec,
        hideCategoryHeaders: true,
        showCategoryChip: true,
      });
      assert.equal(elTimelineHeader.querySelector(".tl-now-badge"), null);
      assert.equal(elTimelineBody.querySelector(".tl-category-row"), null);
      assert.ok(elTimelineBody.innerHTML.includes('class="tl-ch-cat"'));
      assert.ok(elTimelineBody.innerHTML.includes("width:2180px"));
    },
  );
});

test("renderLogoHtml and syncRenderedLogoThemes select and swap dark/light logo variants", () => {
  const ch = makeChannel({
    logo: "/logos/dark000000000001.png",
    logo_light: "/logos/light00000000002.png",
  });
  const htmlDark = renderLogoHtml(ch, "dark");
  assert.ok(htmlDark.includes('src="/logos/dark000000000001.png"'));
  assert.ok(htmlDark.includes('data-logo-dark="/logos/dark000000000001.png"'));
  assert.ok(htmlDark.includes('data-logo-light="/logos/light00000000002.png"'));

  const htmlLight = renderLogoHtml(ch, "light");
  assert.ok(htmlLight.includes('src="/logos/light00000000002.png"'));

  const doc = new FakeDocument();
  const wrap = doc.createElement("div");
  wrap.innerHTML = htmlDark;
  const img = wrap.querySelector("img[data-logo-dark]");
  assert.equal(img.src, "/logos/dark000000000001.png");

  syncRenderedLogoThemes(wrap, "light");
  assert.equal(img.src, "/logos/light00000000002.png");
  syncRenderedLogoThemes(wrap, "dark");
  assert.equal(img.src, "/logos/dark000000000001.png");
});

test("renderProgramChannelIdentHtml and renderProgramDetailBodyHtml render rich escaped metadata", () => {
  const ch = makeChannel({
    chno: 1108,
    name: 'RDS <"Live">',
    callsign: "RDS",
    category_name: "Sports",
    language: "fr",
    quality_tier: "fhd",
  });
  const identHtml = renderProgramChannelIdentHtml(ch, "dark");
  assert.ok(identHtml.includes("1108"));
  assert.ok(identHtml.includes("RDS &lt;&quot;Live&quot;&gt;"));
  assert.ok(identHtml.includes("FHD"));
  assert.ok(identHtml.includes("RDS • Sports"));

  const nowSec = 1_764_001_200;
  const fullDesc =
    "Full untruncated broadcast description <tag> with enough detail to wrap naturally in the modal body.";
  const liveBody = renderProgramDetailBodyHtml({
    channel: ch,
    program: {
      title: "HockeyNight",
      sub_title: "S02E05 · Playoffs Game 1",
      description: fullDesc,
      category: "Sports, Hockey",
      episode_num: "S02E05",
      air_date: "2026-12-01",
      rating: "PG",
      is_new: true,
      is_live_airing: true,
      start_timestamp: nowSec - 600,
      stop_timestamp: nowSec + 1200,
    },
    timezone: "UTC",
    nowSec,
  });
  assert.ok(liveBody.includes("Playoffs Game 1"));
  assert.ok(!liveBody.includes("S02E05 · Playoffs Game 1"));
  assert.ok(liveBody.includes("ON NOW"));
  assert.ok(liveBody.includes(">LIVE</span>"));
  assert.ok(liveBody.includes(">NEW</span>"));
  assert.ok(liveBody.includes(">S02E05</span>"));
  assert.ok(liveBody.includes(">PG</span>"));
  assert.ok(liveBody.includes("30 min"));
  assert.ok(liveBody.includes("20 min left"));
  assert.ok(liveBody.includes("width:33.3%"));
  assert.ok(liveBody.includes("Full untruncated broadcast description &lt;tag&gt;"));
  assert.ok(liveBody.includes("Sports, Hockey"));
  assert.ok(liveBody.includes("Original Air Date"));
  assert.ok(liveBody.includes("2026-12-01"));
  assert.ok(liveBody.includes(">FR</dd>"));
  assert.ok(!liveBody.includes("Watch Live"));

  const sparseBody = renderProgramDetailBodyHtml({
    channel: makeChannel({ language: "" }),
    program: {
      title: "Classic Film",
      sub_title: "1994",
      description: "",
      air_date: "1994",
      start_timestamp: nowSec + 3600,
      stop_timestamp: nowSec + 9000,
    },
    timezone: "UTC",
    nowSec,
  });
  assert.ok(!sparseBody.includes("program-modal-subtitle"));
  assert.ok(!sparseBody.includes("ON NOW"));
  assert.ok(sparseBody.includes("1 hr 30 min"));
  assert.ok(sparseBody.includes("Release Year"));
  assert.ok(sparseBody.includes("No program description available."));

  const nullProgBody = renderProgramDetailBodyHtml({
    channel: ch,
    program: null,
    timezone: "UTC",
    nowSec,
  });
  assert.ok(nullProgBody.includes("Live Broadcast"));
  assert.ok(
    nullProgBody.includes("No program description listed for this time slot."),
  );
  assert.ok(nullProgBody.includes(">FR</dd>"));
  assert.ok(!nullProgBody.includes("progress-track"));

  const nullProgNoLang = renderProgramDetailBodyHtml({
    channel: makeChannel({ language: "" }),
    program: null,
    timezone: "UTC",
    nowSec,
  });
  assert.ok(!nullProgNoLang.includes("program-meta-grid"));
});

test("renderPlayerGuideListHtml renders clickable schedule buttons with NOW pill and selection state", () => {
  const nowSec = 1_764_001_200;
  assert.equal(
    renderPlayerGuideListHtml({
      entries: [],
      nowProgram: null,
      selectedIndex: -1,
      timezone: "UTC",
      nowSec,
    }),
    '<div class="epg-empty">No upcoming listings available.</div>',
  );

  const liveProg = {
    title: "Live <News>",
    start_timestamp: nowSec - 600,
    stop_timestamp: nowSec + 1200,
  };
  const nextProg = {
    title: "Next <Movie>",
    start_timestamp: nowSec + 1200,
    stop_timestamp: nowSec + 4800,
  };

  const html = renderPlayerGuideListHtml({
    entries: [liveProg, nextProg],
    nowProgram: liveProg,
    selectedIndex: 1,
    timezone: "UTC",
    nowSec,
  });
  assert.ok(html.includes('data-guide-idx="0"'));
  assert.ok(html.includes('data-guide-idx="1"'));
  assert.ok(
    html.includes(
      'class="upcoming-item is-live" data-guide-idx="0" aria-pressed="false"',
    ),
  );
  assert.ok(
    html.includes(
      'class="upcoming-item is-selected" data-guide-idx="1" aria-pressed="true"',
    ),
  );
  assert.ok(html.includes('<span class="upcoming-now-pill">NOW</span>'));
  assert.ok(html.includes("Live &lt;News&gt;"));
  assert.ok(html.includes("Next &lt;Movie&gt;"));

  const doc = new FakeDocument();
  const titleEl = doc.createElement("h2");
  const bodyEl = doc.createElement("div");
  const ch = makeChannel({ name: "CBC News", language: "en" });
  renderProgramDetailInto({
    elTitle: titleEl,
    elBody: bodyEl,
    channel: ch,
    program: liveProg,
    timezone: "UTC",
    nowSec,
  });
  assert.equal(titleEl.textContent, "Live <News>");
  assert.ok(bodyEl.innerHTML.includes("ON NOW"));

  renderProgramDetailInto({
    elTitle: titleEl,
    elBody: bodyEl,
    channel: ch,
    program: null,
    timezone: "UTC",
    nowSec,
  });
  assert.equal(titleEl.textContent, "CBC News");
  assert.ok(bodyEl.innerHTML.includes("Live Broadcast"));
});

test("renderCardHtml and renderTimelineViewDom render greyed-out non-interactive missing channels with reason chips", () => {
  const missingFailed = {
    chno: 334,
    channel_number: "334",
    name: "Adult Swim",
    callsign: "ADSM",
    status: "failed_validation",
    reason: "Stream validation failed: HTTP 503",
  };
  const missingExcluded = {
    chno: 550,
    channel_number: "550",
    name: "Stingray Jazz",
    callsign: null,
    status: "excluded",
    reason: "Audio channel excluded by configuration",
  };

  const cardFailed = renderCardHtml(missingFailed, "UTC");
  assert.ok(cardFailed.includes('class="channel-card is-missing"'));
  assert.ok(cardFailed.includes('data-missing-chno="334"'));
  assert.ok(!cardFailed.includes('aria-disabled="true"'));
  assert.ok(cardFailed.includes('aria-label="Adult Swim — Failed Validation"'));
  assert.ok(!cardFailed.includes("data-chno="));
  assert.ok(!cardFailed.includes('tabindex="0"'));
  assert.ok(!cardFailed.includes("play-hint"));
  assert.ok(cardFailed.includes('class="missing-chip is-failed-validation"'));
  assert.ok(cardFailed.includes(">Failed Validation</span>"));
  assert.ok(cardFailed.includes("Stream validation failed: HTTP 503"));

  const cardExcl = renderCardHtml(missingExcluded, "UTC");
  assert.ok(cardExcl.includes('class="missing-chip is-excluded"'));
  assert.ok(cardExcl.includes(">Excluded</span>"));

  const doc = new FakeDocument();
  const elTimelineView = doc.createElement("div");
  const elTimelineHeader = doc.createElement("div");
  const elTimelineBody = doc.createElement("div");
  doc.body.appendChild(elTimelineView);
  elTimelineView.appendChild(elTimelineHeader);
  elTimelineView.appendChild(elTimelineBody);

  withGlobals(
    doc,
    {
      getComputedStyle: () => ({
        getPropertyValue: () => "255px",
      }),
    },
    () => {
      renderTimelineViewDom({
        elTimelineView,
        elTimelineHeader,
        elTimelineBody,
        groups: [
          {
            category_id: "all",
            category_name: "",
            channels: [makeChannel({ chno: 108, channel_number: "108" }), missingFailed],
          },
        ],
        timezone: "UTC",
        timelineOffsetSec: 0,
        nowSec: 1_764_001_200,
        hideCategoryHeaders: true,
        showCategoryChip: true,
      });

      const missingRows = elTimelineBody.querySelectorAll(".tl-row.is-missing");
      assert.equal(missingRows.length, 1);
      const missingCell = missingRows[0].querySelector(".tl-ch-cell.is-missing");
      assert.ok(missingCell);
      assert.equal(missingCell.dataset.chno, undefined);
      assert.equal(missingCell.getAttribute("aria-disabled"), null);
      assert.equal(missingCell.getAttribute("tabindex"), null);
      const chip = missingRows[0].querySelector(".missing-chip.is-failed-validation");
      assert.ok(chip);
      assert.equal(chip.textContent, "Failed Validation");
      const emptyHint = missingRows[0].querySelector(".tl-empty-hint.is-missing");
      assert.ok(emptyHint);
      const reasonEl = emptyHint.querySelector(".tl-missing-reason");
      assert.ok(reasonEl);
      assert.equal(reasonEl.textContent, "Stream validation failed: HTTP 503");
    },
  );
});

test("missing channel Rescan button renders only for admin failed_validation rows with channel_id", () => {
  const failedWithCid = {
    channel_id: "500001",
    chno: 501,
    channel_number: "501",
    name: "Example Channel",
    callsign: "EXCH",
    status: "failed_validation",
    reason: "Stream validation failed: Offline placeholder stream",
  };
  const unmatchedWithCid = {
    ...failedWithCid,
    channel_id: "200001",
    status: "unmatched",
    reason: "No match in iptv-org database",
  };
  const failedNoCid = {
    ...failedWithCid,
    channel_id: "",
  };

  assert.ok(!renderMissingCardHtml(failedWithCid, { isAdmin: false }).includes("missing-rescan-btn"));
  assert.ok(!renderMissingCardHtml(unmatchedWithCid, { isAdmin: true }).includes("missing-rescan-btn"));
  assert.ok(!renderMissingCardHtml(failedNoCid, { isAdmin: true }).includes("missing-rescan-btn"));

  const adminCardHtml = renderMissingCardHtml(failedWithCid, { isAdmin: true });
  assert.ok(adminCardHtml.includes('class="missing-rescan-btn"'));
  assert.ok(adminCardHtml.includes('data-rescan-channel-id="500001"'));
  assert.ok(adminCardHtml.includes(">Rescan</button>"));

  const busyCardHtml = renderMissingCardHtml(failedWithCid, {
    isAdmin: true,
    rescanningChannelId: "500001",
  });
  assert.ok(busyCardHtml.includes(" disabled"));
  assert.ok(busyCardHtml.includes(">Rescanning…</button>"));

  const doc = new FakeDocument();
  const elTimelineView = doc.createElement("div");
  const elTimelineHeader = doc.createElement("div");
  const elTimelineBody = doc.createElement("div");
  elTimelineView.appendChild(elTimelineHeader);
  elTimelineView.appendChild(elTimelineBody);
  withGlobals(
    doc,
    { getComputedStyle: () => ({ getPropertyValue: () => "255px" }) },
    () => {
      renderTimelineViewDom({
        elTimelineView,
        elTimelineHeader,
        elTimelineBody,
        groups: [
          {
            category_id: "all",
            category_name: "",
            channels: [failedWithCid, unmatchedWithCid],
          },
        ],
        timezone: "UTC",
        timelineOffsetSec: 0,
        nowSec: 1_764_001_200,
        hideCategoryHeaders: true,
        isAdmin: true,
      });
      const btns = elTimelineBody.querySelectorAll(".missing-rescan-btn");
      assert.equal(btns.length, 1);
      assert.equal(btns[0].dataset.rescanChannelId, "500001");
      assert.equal(btns[0].getAttribute("aria-label"), "Rescan 501 Example Channel");
      const emptyHint = elTimelineBody.querySelector(".tl-empty-hint.is-missing");
      assert.ok(emptyHint);
      assert.ok(emptyHint.querySelector(".missing-rescan-btn"));
      assert.ok(emptyHint.querySelector(".tl-missing-reason"));
    },
  );

  // Sibling button disabled while another channel is rescanning; feedback badges render.
  const otherFailed = {
    ...failedWithCid,
    channel_id: "500002",
    chno: 502,
    channel_number: "502",
    name: "Second Channel",
  };
  const siblingHtml = renderMissingCardHtml(otherFailed, {
    isAdmin: true,
    rescanningChannelId: "500001",
    rescanFeedback: {
      channelId: "500002",
      kind: "error",
      text: "Tuner busy",
    },
  });
  assert.ok(siblingHtml.includes(" disabled"));
  assert.ok(siblingHtml.includes(">Rescan</button>"));
  assert.ok(siblingHtml.includes("missing-rescan-status is-error"));
  assert.ok(siblingHtml.includes("Tuner busy"));

  const okFeedbackHtml = renderMissingCardHtml(otherFailed, {
    isAdmin: true,
    rescanFeedback: {
      channelId: "500002",
      kind: "ok",
      text: "No change",
    },
  });
  assert.ok(okFeedbackHtml.includes("missing-rescan-status is-ok"));
  assert.ok(okFeedbackHtml.includes("No change"));
});

test("password toggle helpers and ClipboardCopyHelper.flashButtonClass synchronize ARIA and timers", () => {
  const doc = new FakeDocument();
  const root = doc.createElement("div");
  const inp = doc.createElement("input");
  inp.id = "secret-inp";
  inp.type = "password";
  const btn = doc.createElement("button");
  btn.setAttribute("data-toggle-password", "secret-inp");
  btn.setAttribute("data-toggle-label", "Secret");
  btn.setAttribute("aria-pressed", "false");
  btn.textContent = "Show";
  root.appendChild(inp);
  root.appendChild(btn);
  doc.register(inp);
  doc.register(btn);
  doc.body.appendChild(root);

  const scheduled = [];
  let cleared = 0;
  let nextId = 1;
  const fakeWin = {
    setTimeout(cb) {
      const id = nextId++;
      scheduled.push({ id, cb });
      return id;
    },
    clearTimeout() {
      cleared += 1;
    },
  };

  withGlobals(doc, fakeWin, () => {
    assert.equal(togglePasswordFieldVisibility(btn), true);
    assert.equal(inp.type, "text");
    assert.equal(btn.textContent, "Hide");
    assert.equal(btn.getAttribute("aria-pressed"), "true");
    assert.equal(btn.getAttribute("aria-label"), "Hide Secret");

    resetPasswordFieldToggles(root);
    assert.equal(inp.type, "password");
    assert.equal(btn.textContent, "Show");
    assert.equal(btn.getAttribute("aria-pressed"), "false");
    assert.equal(btn.getAttribute("aria-label"), "Show Secret");

    setPasswordFieldVisibility(inp, btn, true, { showLabel: "Reveal" });
    assert.equal(btn.textContent, "Hide");
    setPasswordFieldVisibility(inp, btn, false, { showLabel: "Reveal" });
    assert.equal(btn.textContent, "Reveal");
    assert.equal(btn.getAttribute("aria-label"), "Reveal Secret");

    // flashButtonClass toggles class, replaces prior timer on double-click, and cleans up.
    const helper = createClipboardCopyHelper();
    const iconBtn = doc.createElement("button");
    helper.flashButtonClass(iconBtn, "is-copied", 1500);
    assert.equal(iconBtn.classList.contains("is-copied"), true);
    helper.flashButtonClass(iconBtn, "is-copied", 1500);
    assert.equal(cleared, 1);
    assert.equal(iconBtn.classList.contains("is-copied"), true);
    scheduled.at(-1).cb();
    assert.equal(iconBtn.classList.contains("is-copied"), false);

    helper.flashButtonClass(iconBtn, "is-copied", 1500);
    helper.clearTimers();
    assert.equal(cleared, 2);
  });
});
