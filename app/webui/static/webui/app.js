document.addEventListener("DOMContentLoaded", () => {
  const menuBtn = document.querySelector("[data-toggle-sidebar]");
  const sidebar = document.querySelector(".sidebar");
  if (menuBtn && sidebar) {
    menuBtn.addEventListener("click", () => sidebar.classList.toggle("open"));
  }

  document.querySelectorAll("[data-copy-target]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const target = document.getElementById(btn.dataset.copyTarget);
      if (!target) return;
      try {
        await navigator.clipboard.writeText(target.textContent.trim());
        const prev = btn.textContent;
        btn.textContent = "Copied";
        setTimeout(() => { btn.textContent = prev; }, 1400);
      } catch (_err) {
        // Ignore clipboard errors in non-HTTPS contexts.
      }
    });
  });

  const startLiveRefresh = (url, content, button, status) => {
    if (!url || !content || !button || !status) return;
    let inFlight = false;
    let timer;
    const refresh = async () => {
      if (inFlight) return;
      inFlight = true;
      button.disabled = true;
      try {
        const res = await fetch(url, {
          headers: { Accept: "text/html" },
          cache: "no-store",
        });
        if (!res.ok || res.redirected) throw new Error("Live update unavailable");
        const html = await res.text();
        const scrollTarget = content.matches(".table-wrap")
          ? content : content.querySelector(".table-wrap");
        const scroll = scrollTarget?.scrollLeft ?? 0;
        content.innerHTML = html;
        const updatedScrollTarget = content.matches(".table-wrap")
          ? content : content.querySelector(".table-wrap");
        if (updatedScrollTarget) updatedScrollTarget.scrollLeft = scroll;
        status.textContent = "Updates every 5 seconds";
      } catch (_err) {
        status.textContent = "Refresh failed; retrying automatically.";
      } finally {
        button.disabled = false;
        inFlight = false;
      }
    };
    const schedule = () => {
      clearTimeout(timer);
      timer = setTimeout(async () => {
        if (!document.hidden) await refresh();
        schedule();
      }, 5000);
    };
    button.addEventListener("click", () => {
      refresh();
      schedule();
    });
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) refresh();
      schedule();
    });
    schedule();
  };

  document.querySelectorAll("[data-activity-log-url]").forEach((box) => {
    startLiveRefresh(
      box.dataset.activityLogUrl,
      box.querySelector("[data-activity-log-content]"),
      box.querySelector("[data-activity-log-refresh]"),
      box.querySelector("[data-activity-log-status]"),
    );
  });
  document.querySelectorAll("[data-sync-status-url]").forEach((box) => {
    startLiveRefresh(
      box.dataset.syncStatusUrl,
      box.querySelector("[data-sync-status-content]"),
      box.querySelector("[data-sync-status-refresh]"),
      box.querySelector("[data-sync-status-status]"),
    );
  });
});
