"""Wait until the parent assigns the OS budget before importing any model code."""
import os
import sys
if sys.stdin.buffer.readline()!=b'GO\n':raise SystemExit(2)
os.environ['ENGINEERING_MEMORY_WORKER']='1'
from resource_limits import numeric_environment,join_worker_budget
join_worker_budget()
os.environ.update(numeric_environment())
from mcp_proxy import main
main()
