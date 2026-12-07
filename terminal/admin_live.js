const liveRows = document.querySelector("#live");
const pauseButton = document.querySelector("#pause");
const rowLimit = Number(liveRows.dataset.limit);
let cursor = liveRows.dataset.since;
let feed;

function connect() {
  feed = new EventSource("/events?since=" + encodeURIComponent(cursor));
  feed.onmessage = (event) => {
    const records = JSON.parse(event.data).slice(-rowLimit);
    liveRows.querySelector("[data-empty]")?.remove();
    for (const record of records) {
      const row = liveRows.insertRow(0);
      for (const value of [record.time, record.event, record.radio, record.room]) {
        row.insertCell().textContent = value;
      }
    }
    while (liveRows.rows.length > rowLimit) liveRows.deleteRow(-1);
    cursor = event.lastEventId;
  };
}

pauseButton.addEventListener("click", () => {
  if (feed) {
    feed.close();
    feed = null;
  } else {
    connect();
  }
  pauseButton.textContent = feed ? "Pause updates" : "Resume updates";
  pauseButton.setAttribute("aria-pressed", String(!feed));
});

connect();
