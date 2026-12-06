// Opens Plaid's bank-login window. The bank password goes to Plaid, never to this app.
(function () {
  var button = document.getElementById("plaid-connect");
  var status = document.getElementById("plaid-status");
  if (!button) return;

  function say(text) { status.textContent = text; }
  function post(url, body) {
    return fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) })
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || "Something went wrong."); return j; }); });
  }

  button.addEventListener("click", function () {
    button.disabled = true;
    say("Opening Plaid…");
    post("/plaid/link-token").then(function (t) {
      var handler = Plaid.create({
        token: t.link_token,
        onSuccess: function (publicToken, meta) {
          say("Connecting and pulling transactions…");
          post("/plaid/exchange", { public_token: publicToken, institution: meta.institution ? meta.institution.name : "" })
            .then(function (r) { window.location = "/settings?msg=" + encodeURIComponent(r.message); })
            .catch(function (e) { say(e.message); button.disabled = false; });
        },
        onExit: function () { say(""); button.disabled = false; }
      });
      handler.open();
    }).catch(function (e) { say(e.message); button.disabled = false; });
  });
})();
