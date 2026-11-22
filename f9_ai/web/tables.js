// Sortable tables: a click on the head of a column sorts the rows of its table by it, and again the other way. Each
// table keeps its sort, by its column heads, when the page draws it again. A table with data-sorted="server" shows
// a page of rows that the server sorted, and sorts itself.
const TableSort = (() => {
  const sorts = {};  // by the column heads of a table: [column, 1 up or -1 down]
  const heads = (table) => [...table.rows[0]?.cells || []].filter((cell) => cell.tagName === "TH");
  const key = (table) => heads(table).map((cell) => cell.textContent.trim()).join("|");
  // A number such as 12, $0.42, 1,234 or 85 %, which sorts by its value; else text, with the numbers in it in order.
  const number = (text) => (/^\$?-?[\d,]*\.?\d+\s*%?$/.test(text) ? Number(text.replace(/[$,%\s]/g, "")) : null);

  function compare(a, b) {
    const x = number(a);
    const y = number(b);
    if (x !== null && y !== null) return x - y;
    if (x !== null || y !== null) return x !== null ? -1 : 1;  // numbers before words such as "-"
    return a.localeCompare(b, undefined, {numeric: true, sensitivity: "base"});
  }

  function sort(table, column, direction) {
    const rows = [...table.rows].slice(1).filter((row) => row.cells.length > column);
    rows.sort((first, second) => direction * compare(first.cells[column].textContent.trim(), second.cells[column].textContent.trim()));
    for (const row of rows) row.parentNode.appendChild(row);
    heads(table).forEach((cell, index) => {
      if (index === column) cell.dataset.sort = String(direction);
      else delete cell.dataset.sort;
    });
  }

  // Sort the tables in `root` that were sorted before it was drawn again.
  function apply(root) {
    for (const table of root.querySelectorAll("table:not([data-sorted=server])")) {
      const found = sorts[key(table)];
      if (found && heads(table).length) sort(table, found[0], found[1]);
    }
  }

  document.addEventListener("click", (event) => {
    const cell = event.target.closest("th");
    const table = cell && cell.closest("table");
    if (!table || table.rows[0] !== cell.parentNode || table.dataset.sorted === "server") return;
    const column = heads(table).indexOf(cell);
    const before = sorts[key(table)];
    const direction = before && before[0] === column ? -before[1] : 1;
    sorts[key(table)] = [column, direction];
    sort(table, column, direction);
  });

  return {apply, compare};
})();
