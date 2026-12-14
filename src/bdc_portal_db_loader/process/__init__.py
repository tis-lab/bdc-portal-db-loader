"""The process-* commands: the SQL files of db/sql/synthetic, run for a loaded release.

Each module runs one file and gives the same results as the file; each command is
independent of the others (no handoff between them), as long as they run in the file
order: 01 refresh-index, 02 refresh-catalog, 03 verify-index, 04 audit-index-age.
process_all runs them in that order.
"""
