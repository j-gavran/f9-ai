// Pages of a long list, such as the subforums: its viewer picks how many show at once, and goes to the next page or
// back. How many is kept in this browser, for every list; the page of each list, while the tab is open.
const Pager = (() => {
  const SIZES = [10, 25, 50, 100];
  const KEY = "f9-swarm-page-size";
  const pages = {};  // by list: the page it shows, from 0
  let changed = () => {};  // what draws the page again: the page's own refresh

  function size() {
    try {
      const found = Number(localStorage.getItem(KEY));
      return SIZES.includes(found) ? found : SIZES[0];
    } catch (error) {
      return SIZES[0];
    }
  }

  // The items of `list` that its page shows now, and the controls of its pages: none for a list of one page.
  function slice(list, items) {
    const per = size();
    const count = Math.max(1, Math.ceil(items.length / per));
    const at = Math.min(pages[list] || 0, count - 1);
    pages[list] = at;
    const shown = items.slice(at * per, at * per + per);
    if (items.length <= SIZES[0]) return {shown, controls: ""};
    const options = SIZES.map((n) => `<option value="${n}" ${n === per ? "selected" : ""}>${n}</option>`).join("");
    const controls = `<div class="pager" data-pager="${list}">
      <button type="button" data-turn="-1" ${at ? "" : "disabled"}>&larr; Previous</button>
      <span class="meta">${at * per + 1}&ndash;${Math.min(items.length, at * per + per)} of ${items.length}</span>
      <button type="button" data-turn="1" ${at < count - 1 ? "" : "disabled"}>Next &rarr;</button>
      <label class="meta">Show <select data-per aria-label="How many show at once">${options}</select> at once</label></div>`;
    return {shown, controls};
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest?.("[data-pager] [data-turn]");
    if (!button || button.disabled) return;
    const list = button.closest("[data-pager]").dataset.pager;
    pages[list] = Math.max(0, (pages[list] || 0) + Number(button.dataset.turn));
    changed();
    window.scrollTo({top: 0});
  });
  document.addEventListener("change", (event) => {
    const select = event.target.closest?.("[data-pager] select[data-per]");
    if (!select) return;
    const list = select.closest("[data-pager]").dataset.pager;
    const first = (pages[list] || 0) * size();  // the first item shown stays in sight
    try { localStorage.setItem(KEY, select.value); } catch (error) {}
    pages[list] = Math.floor(first / size());
    changed();
  });

  return {slice, onChange: (draw) => { changed = draw; }, SIZES};
})();
