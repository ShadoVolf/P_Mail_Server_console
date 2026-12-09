(function () {
  class LogSocket {
    constructor(onMessage, onState) {
      this.onMessage = onMessage;
      this.onState = onState;
      this.ws = null;
      this.delay = 1000;
      this.closed = false;
    }

    connect() {
      if (this.closed) return;
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      const token = sessionStorage.getItem("pmail_admin_token") || "";
      const qs = token ? `?token=${encodeURIComponent(token)}` : "";
      this.ws = new WebSocket(`${proto}//${location.host}/ws/logs${qs}`);
      this.ws.onopen = () => {
        this.delay = 1000;
        this.onState(true);
      };
      this.ws.onmessage = (evt) => {
        try {
          this.onMessage(JSON.parse(evt.data));
        } catch (_) {}
      };
      this.ws.onclose = () => {
        this.onState(false);
        if (!this.closed) {
          setTimeout(() => {
            this.delay = Math.min(this.delay * 1.5, 10000);
            this.connect();
          }, this.delay);
        }
      };
      this.ws.onerror = () => this.ws && this.ws.close();
    }

    close() {
      this.closed = true;
      if (this.ws) this.ws.close();
    }
  }

  window.PMailWS = LogSocket;
})();
