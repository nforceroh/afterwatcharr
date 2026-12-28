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

  // Poll sync status while a Sync All run is active.
  const syncBox = document.querySelector("[data-sync-status-url]");
  if (syncBox && syncBox.dataset.syncRunning === "true") {
    const url = syncBox.dataset.syncStatusUrl;
    const interval = setInterval(async () => {
      try {
        const res = await fetch(url, { headers: { Accept: "text/html" } });
        if (!res.ok) return;
        const html = await res.text();
        syncBox.innerHTML = html;
        if (!html.includes('data-running="true"')) {
          clearInterval(interval);
        }
      } catch (_err) {
        clearInterval(interval);
      }
    }, 2500);
  }
});
