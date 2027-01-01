document.querySelectorAll(".news-filters").forEach((filters) => {
  const news = filters.closest(".news");
  const buttons = filters.querySelectorAll("button");
  const years = news.querySelectorAll("tbody");
  const empty = news.querySelector(".news-empty");

  function filterNews(selected) {
    buttons.forEach((button) => button.setAttribute("aria-pressed", button === selected));
    const kind = selected.dataset.filter;
    years.forEach((year) => {
      year.querySelectorAll("tr[data-kind]").forEach((row) => {
        row.hidden = kind !== "all" && row.dataset.kind !== kind;
      });
      year.hidden = !year.querySelector("tr[data-kind]:not([hidden])");
    });
    empty.hidden = Boolean(news.querySelector("tbody:not([hidden])"));
  }

  buttons.forEach((button) => button.addEventListener("click", () => filterNews(button)));
  filters.hidden = false;
});
