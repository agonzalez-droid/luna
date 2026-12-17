"""Data Collector (Blueprint 6.1).

Pulls prices, macro series and SEC filings/facts into the point-in-time Store.
Every row carries `as_of` (what date the fact is about) and `known_at` (when
it became knowable). For EDGAR facts `known_at` is the filing date, never the
download time; that is the whole reason this service exists.
"""
