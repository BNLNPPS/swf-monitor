"""Fetching a log that a harvester submit host serves.

The one fetch for every reader of those hosts: the batch-record capture
and the job study's live fallback (condor event logs), and the harvester
stdout capture (pilot stdout).

The hosts serve over TLS with a chain this host's trust store does not
carry; the content is an operational log inside the facility and no
credential travels either way. A log the host has compressed is served
under its plain name by content negotiation, and a request that accepts
only the identity encoding is refused with 406 Not Acceptable. Python's
urllib sends identity by default, so every request here accepts gzip and
the caller learns whether the body came compressed.
"""
import ssl
import urllib.request
import zlib

GZIP_MAGIC = b'\x1f\x8b'


def fetch(url, *, agent, timeout_s, max_bytes):
    """``(raw, compressed)`` for the log at ``url``: at most ``max_bytes``
    as served, and whether they are gzip. Raises on any failure."""
    context = ssl._create_unverified_context()
    request = urllib.request.Request(
        url, headers={'User-Agent': agent, 'Accept-Encoding': 'gzip'})
    with urllib.request.urlopen(request, timeout=timeout_s,
                                context=context) as response:
        raw = response.read(max_bytes)
        encoding = (response.headers.get('Content-Encoding') or '').lower()
    return raw, encoding == 'gzip' or raw[:2] == GZIP_MAGIC


def fetch_text(url, *, agent, timeout_s, max_bytes):
    """The log at ``url`` as text, decompressed when it came compressed,
    at most ``max_bytes`` of it. Raises on any failure."""
    raw, compressed = fetch(url, agent=agent, timeout_s=timeout_s,
                            max_bytes=max_bytes)
    if compressed:
        raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, max_bytes)
    return raw.decode('utf-8', errors='replace')
