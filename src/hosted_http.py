"""Restrict browser-configured replay traffic to public HTTPS destinations."""
import ipaddress
import socket
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter


def public_https_origin(url):
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment
            or parts.port == 0 or any(char.isspace() or char == "\\" for char in url)):
        raise ValueError("Enter a public HTTPS API base URL")
    return parts


def public_addresses(host):
    records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = tuple(dict.fromkeys(record[4][0] for record in records))
    parsed = dict.fromkeys(map(ipaddress.ip_address, addresses))
    if not addresses or any(not address.is_global or address.is_multicast for address in parsed):
        raise ValueError("API hostname must resolve only to public addresses")
    return addresses


class PublicHTTPSAdapter(HTTPAdapter):
    def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
        try:
            parts = public_https_origin(request.url.split("?", 1)[0])
            addresses = public_addresses(parts.hostname)
        except (OSError, ValueError) as exc:
            raise requests.exceptions.ConnectionError("Market API has no permitted public address") from exc
        # Connect to a checked address while retaining the original TLS identity and Host header.
        address = next((candidate for candidate in addresses if ":" not in candidate), addresses[0])
        host, tls = self.build_connection_pool_key_attributes(request, verify, cert)
        host["host"] = address
        tls.update(server_hostname=parts.hostname, assert_hostname=parts.hostname)
        request.headers["Host"] = parts.netloc
        return self.poolmanager.connection_from_host(**host, pool_kwargs=tls)


class HostedHTTP:
    @staticmethod
    def request(method, url, **kwargs):
        with requests.Session() as session:
            session.trust_env = False
            session.mount("https://", PublicHTTPSAdapter())
            return session.request(method, url, **kwargs)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)
