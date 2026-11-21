"""The periodic review of the work queue (D-roadmap-review-modes, the RR-* tasks).

One package for the whole family: the passes and when they fall due (`due`), and, as the RR
tasks land, the findings engine, the mechanical apply and the proposals. A module here imports
only from below (core, config, other services), never from `api` or `surfaces`.
"""
