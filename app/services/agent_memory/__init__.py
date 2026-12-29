"""Local, read-only preference recall for the agent and workbench.

The rating ledger remains authoritative. The optional cache contains only
motion descriptors. No model service, request transcript or published score
is involved in updating a memory.
"""

MOTION_DIM = 14
EDIT_DIM = 8
