"""Read-only copy of legacy search/card semantics over explicit metadata exports.

No imports from bot/downloader, legacy playback, HTTP, cookies, or any DB.
An export is an independently populated source catalog, not a stream response.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from bisect import bisect_left
from collections import defaultdict

from web_stage.metadata_search import (
    AuthorizedMetadataSource, CAP, HEX, _file, _sha, _match_quality,
    fold, req, validate_row, words,
)

MAX_EXPORT_BYTES = 16 * 1024**2
MAX_EXPORT_ROWS = 20000
EXPORT_FIELDS = {'source_id', 'title', 'artists', 'duration_ms', 'explicit'}
ORIGINS = {'authorized_export', 'test_fixture'}


class LegacyMetadataExport:
    """Immutable metadata card search, with strict source-specific identity.

    Legacy search combined title and performer terms and ranked exact matches
    ahead of partials. Keep that behavior, but search indexed pure cards only.
    Same names across providers/versions remain separate, never a playback ID.
    """

    def __init__(self, path, *, provider, expected_sha, mode, approved=False):
        req(approved is True and mode in ('preview', 'staging'), 'metadata_approval_required')
        req(provider in ('soundcloud', 'hitmo'), 'metadata_source')
        req(isinstance(expected_sha, str) and HEX.fullmatch(expected_sha), 'metadata_digest')
        self.path = _file(path, MAX_EXPORT_BYTES)
        with self.path.open('rb') as raw:
            blob = raw.read(MAX_EXPORT_BYTES + 1)
        req(len(blob) <= MAX_EXPORT_BYTES and hashlib.sha256(blob).hexdigest() == expected_sha, 'metadata_digest')
        obj = json.loads(blob)
        req(isinstance(obj, dict) and set(obj) == {'schema','provider','origin','cards'}, 'metadata_export')
        req(obj['schema'] == 'freedom.metadata-export.v1' and obj['provider'] == provider and obj['origin'] in ORIGINS, 'metadata_export')
        req(obj['origin'] != 'test_fixture' or mode == 'preview', 'metadata_fixture_preview_only')
        cards = obj['cards']
        req(isinstance(cards, list) and 1 <= len(cards) <= MAX_EXPORT_ROWS, 'metadata_bounds')
        self.provider = provider
        self.origin = obj['origin']
        self.revision = expected_sha
        self._cards = {}
        postings = defaultdict(set)
        for card in cards:
            req(isinstance(card, dict) and set(card) == EXPORT_FIELDS, 'metadata_export')
            row = validate_row(provider, card)
            sid = row['source_id']
            # Conflicting or duplicate identities reject the entire export.
            req(sid not in self._cards, 'metadata_identity')
            ft, fa = fold(row['title']), fold(' '.join(row['artists']))
            self._cards[sid] = (row, ft, fa)
            for token in set((ft + ' ' + fa).split()):
                postings[token].add(sid)
        self._postings = dict(postings)
        self._terms = sorted(postings)
        self.rows = len(self._cards)

    def search(self, q, offset, limit):
        tokens = words(q)
        if not tokens:
            return [], False
        candidates = None
        for word in tokens:
            matches = set()
            i = bisect_left(self._terms, word)
            while i < len(self._terms) and self._terms[i].startswith(word):
                matches.update(self._postings[self._terms[i]])
                i += 1
            candidates = matches if candidates is None else candidates & matches
            if not candidates:
                return [], False
        ranked = []
        whole = ' '.join(tokens)
        for sid in candidates:
            row, ft, fa = self._cards[sid]
            quality = _match_quality(tokens, ft, fa)
            if quality is None:
                continue
            exact = whole in (ft, fa, fa+' '+ft, ft+' '+fa)
            ranked.append(((-int(exact), -quality[0], -quality[1], sid), row))
        ranked.sort(key=lambda t: t[0])
        return [dict(row, artists=list(row['artists'])) for _, row in ranked[offset:offset+limit]], offset+limit < min(CAP,len(ranked))

    async def fetch(self, q, offset, limit):
        return await asyncio.to_thread(self.search, q, offset, limit)

    def source(self):
        source = AuthorizedMetadataSource(self.provider, self.revision, self.fetch, approved=True)
        source.origin = self.origin
        return source
