"""Is a request that changes something sent by the app's own pages?

The browser says where a request comes from, and a page cannot change what it says:
  Sec-Fetch-Site   'same-origin' for the app's own pages ('none' for something the person did themselves). Right behind any proxy, whatever it does to Host.
  Origin           the page's address. Compared with the address the request was sent to when Sec-Fetch-Site is missing (plain http, older browsers).
A client that is not a browser (a script, curl) sends neither, and is not concerned.
"""
from urllib.parse import urlsplit

from . import clientinfo

READS = ('GET', 'HEAD', 'OPTIONS')


def _address(netloc, scheme):
    """host[:port] in one form: lower case, and without the port when it is the scheme's usual one."""
    netloc = netloc.strip().lower()
    return netloc.removesuffix(':443' if scheme == 'https' else ':80')


def allowed(request):
    if request.method in READS or not request.url.path.startswith('/api/'):
        return True
    site = request.headers.get('sec-fetch-site')
    if site:
        return site.strip().lower() in ('same-origin', 'none')
    origin = request.headers.get('origin')
    if origin is None:
        return True
    try:
        o = urlsplit(origin.strip())
    except ValueError:
        return False
    if o.scheme not in ('http', 'https') or not o.netloc:              # 'null' and the like
        return False
    if o.scheme == 'http' and clientinfo.is_https(request):            # the other way round is a proxy that ends TLS and does not say so
        return False
    hosts = [request.headers.get('host', '')]
    if clientinfo.trusted(clientinfo.peer(request)):
        hosts.append(request.headers.get('x-forwarded-host', '').split(',')[0])
    return _address(o.netloc, o.scheme) in {_address(h, o.scheme) for h in hosts if h.strip()}
