"""Snapshots über WebDAV austauschen (Nextcloud- oder ownCloud-Share)."""

import requests

from . import ExsyncError

MAX_BYTES = 20_000_000


class WebDav:
    def __init__(self, url, user, password, ca_file):
        self.url = url.rstrip("/")
        self.session = requests.Session()
        self.session.auth = (user, password)
        # Manche Server verlangen diese Kopfzeile bei öffentlichen Freigaben.
        self.session.headers["X-Requested-With"] = "XMLHttpRequest"
        self.ca_file = str(ca_file) if ca_file else True

    def _request(self, method, name, ok, **kw):
        try:
            # Keine Weiterleitungen: Zugangsdaten nur an die eingetragene Adresse.
            r = self.session.request(method, f"{self.url}/{name}", timeout=60,
                                     allow_redirects=False, verify=self.ca_file, **kw)
        except requests.exceptions.RequestException as exc:
            raise ExsyncError(f"Speicher nicht erreichbar: {type(exc).__name__}: "
                              f"{str(exc)[:300]}") from None
        if r.status_code in ok:
            return r
        hint = {401: "Freigabe-Token oder Passwort falsch",
                403: "keine Schreib- oder Leserechte im Share",
                404: "Adresse oder Freigabe nicht gefunden",
                507: "Speicherplatz voll"}.get(r.status_code, "unerwartete Antwort")
        raise ExsyncError(f"Speicher meldet {r.status_code} bei {method} {name}: {hint}")

    def put(self, name, blob):
        self._request("PUT", name, {200, 201, 204}, data=blob,
                      headers={"Content-Type": "application/octet-stream"})

    def get(self, name):
        """Dateiinhalt, oder None wenn es die Datei (noch) nicht gibt."""
        r = self._request("GET", name, {200, 404})
        if r.status_code == 404:
            return None
        if len(r.content) > MAX_BYTES:
            raise ExsyncError(f"{name} im Speicher ist unerwartet groß")
        return r.content
