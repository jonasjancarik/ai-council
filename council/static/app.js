// Live updates, folded posts, previews of cited posts and the outline highlight.
(() => {
  // Reload when the board changes, keeping the reader's place.
  if (window.LIVE_KEY) {
    const spot = 'y' + location.pathname;
    const y = sessionStorage.getItem(spot);
    if (y) { scrollTo(0, +y); sessionStorage.removeItem(spot); }
    setInterval(async () => {
      try {
        const r = await fetch(location.pathname + '?state=1', { cache: 'no-store' });
        if (r.ok && (await r.text()) !== window.LIVE_KEY) {
          sessionStorage.setItem(spot, scrollY);
          location.reload();
        }
      } catch (e) { /* the server may be restarting */ }
    }, 4000);
  }

  // Running clocks for members at work.
  const fmt = (s) => s < 60 ? `${s} s` : s < 3600 ? `${Math.floor(s / 60)} min ${s % 60} s`
    : `${Math.floor(s / 3600)} h ${Math.floor(s % 3600 / 60)} min`;
  const tick = () => document.querySelectorAll('.elapsed[data-since]').forEach((el) => {
    el.textContent = fmt(Math.max(0, Math.floor(Date.now() / 1000 - +el.dataset.since)));
  });
  tick(); setInterval(tick, 1000);

  // Long posts start folded.
  document.querySelectorAll('.unfold').forEach((b) => b.addEventListener('click', () => {
    const body = b.previousElementSibling;
    const folded = body.classList.toggle('folded');
    b.textContent = folded ? 'Show the whole post' : 'Fold the post';
    if (folded) body.closest('.post').scrollIntoView({ block: 'nearest' });
  }));

  // Opening a link to a folded post unfolds it.
  const unfoldTarget = () => {
    const el = location.hash && document.querySelector(location.hash);
    const b = el && el.querySelector('.body.folded');
    if (b) b.nextElementSibling.click();
  };
  addEventListener('hashchange', unfoldTarget); unfoldTarget();

  // Hovering a "#12345" link shows the start of that post.
  const box = document.getElementById('preview');
  document.addEventListener('mouseover', (e) => {
    const a = e.target.closest('a.ref');
    if (!a) return;
    const post = document.getElementById('p' + a.dataset.ref);
    if (!post || post.contains(a)) return;
    const head = post.querySelector('header').cloneNode(true);
    head.querySelectorAll('.spacer, .pid, time').forEach((n) => n.remove());
    const text = post.querySelector('.body').innerText.trim().replace(/\s+/g, ' ');
    const p = document.createElement('p');
    p.textContent = text.length > 360 ? text.slice(0, 360).replace(/\s\S*$/, '') + '…' : text;
    const title = post.querySelector('.title');
    box.replaceChildren(...[head, title && title.cloneNode(true), p].filter(Boolean));
    box.hidden = false;
    const r = a.getBoundingClientRect();
    const w = Math.min(440, innerWidth - 24);
    box.style.left = Math.max(12, Math.min(r.left, innerWidth - w - 12)) + 'px';
    const below = r.bottom + 8 + box.offsetHeight < innerHeight;
    box.style.top = (below ? r.bottom + 8 : r.top - box.offsetHeight - 8) + 'px';
  });
  document.addEventListener('mouseout', (e) => { if (e.target.closest('a.ref')) box.hidden = true; });
  addEventListener('scroll', () => { box.hidden = true; }, { passive: true });

  // Highlight the post being read in the outline.
  const links = new Map([...document.querySelectorAll('.outline a')].map((a) => [a.hash.slice(1), a]));
  if (links.size && 'IntersectionObserver' in window) {
    const io = new IntersectionObserver((entries) => {
      entries.forEach((en) => {
        if (!en.isIntersecting) return;
        links.forEach((a) => a.classList.remove('on'));
        const a = links.get(en.target.id);
        if (!a) return;
        a.classList.add('on');
        // Keep the highlighted entry in view inside the sticky side column only.
        const side = a.closest('aside');
        if (side && side.scrollHeight > side.clientHeight) {
          const top = a.getBoundingClientRect().top - side.getBoundingClientRect().top + side.scrollTop;
          if (top < side.scrollTop || top > side.scrollTop + side.clientHeight - 40) side.scrollTop = top - 80;
        }
      });
    }, { rootMargin: '-80px 0px -65% 0px' });
    links.forEach((_, id) => { const el = document.getElementById(id); if (el) io.observe(el); });
  }
})();
