"""Snapshot-Dateien über eine Nextcloud-Freigabe (oder anderes WebDAV) austauschen."""

import requests

from . import ExsyncError

MAX_BYTES = 20_000_000


class WebDav:
    def __init__(self, endpoints, password, ca_file):
        self.endpoints = list(endpoints)
        self.password = password
        self.session = requests.Session()
        # Manche Server verlangen diese Kopfzeile bei öffentlichen Freigaben.
        self.session.headers["X-Requested-With"] = "XMLHttpRequest"
        self.ca_file = str(ca_file) if ca_file else True

    def _request(self, method, name, ok, **kw):
        url, user = self.endpoints[0]
        try:
            # Keine Weiterleitungen: Zugangsdaten nur an die eingetragene Adresse.
            r = self.session.request(method, f"{url}/{name}", timeout=60,
                                     auth=(user, self.password),
                                     allow_redirects=False, verify=self.ca_file, **kw)
        except requests.exceptions.RequestException as exc:
            raise ExsyncError(f"Speicher nicht erreichbar: {type(exc).__name__}: "
                              f"{str(exc)[:300]}") from None
        if r.status_code in ok:
            return r
        # Nur beim Hochladen ist eindeutig, dass es an der Adresse liegen kann.
        if method == "PUT" and r.status_code in {401, 404, 405, 501} and len(self.endpoints) > 1:
            del self.endpoints[0]
            return self._request(method, name, ok, **kw)
        hint = {401: "Freigabelink oder Passwort falsch",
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
