// A notice under the swarm's bar for its user, on every page: their eduVPN session to CERN, while they pledge a
// CERN model, ends within the hour, is over, or was never signed in to; with how to renew it, which takes a click
// when their browser is still signed in at CERN.
const Notice = (() => {
  const SOON = 3600;  // seconds before the end of the session from which it shows
  const at = (epoch) => new Date(epoch * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});

  function cern(found) {
    const box = document.getElementById("notice");
    if (!box) return;
    const renew = "<code>f9-swarm cern vpn login</code>, a click when your browser is still signed in at CERN";
    const left = found && found.ends !== null ? found.ends - Date.now() / 1000 : null;
    let text = "";
    if (found && found.ends === null) {
      text = `Your runner gives no CERN model: sign in to CERN's eduVPN with ${renew}.`;
    } else if (left !== null && left <= 0) {
      text = `Your CERN VPN session ended at ${at(found.ends)}: your runner gives no CERN model until you sign in again with ${renew}.`;
    } else if (left !== null && left < SOON) {
      text = `Your CERN VPN session ends at ${at(found.ends)}, in ${Math.ceil(left / 60)} min: renew it now with ${renew}.`;
    }
    box.innerHTML = text;
    box.hidden = !text;
  }

  return {cern};
})();
