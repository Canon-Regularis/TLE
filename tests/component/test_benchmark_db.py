"""A small run of extra/benchmark_db.py, so that it keeps working as the code
changes. Its timings mean nothing at this size.
"""

import re
from pathlib import Path

from extra import benchmark_db

# Tables that grow, and their aliases in the lookups' SQL.
GROWING = (
    r'duel|challenge|cf_user_cache|user_handle|starboard_message_v1|rated_vcs'
    r'|rated_vc_users|rating_change|problem2|contest_result_entry|u|r|e'
)


async def test_a_small_run_times_every_case_and_reads_by_indexes_after(
    tmp_path: Path,
) -> None:
    report = await benchmark_db.run(tmp_path / 'run', scale=0.002, repeat=1)

    # Plain ASCII: written to a file or a pipe on Windows, other characters
    # would fail at the end of a long run.
    report.encode('ascii')

    sizes = benchmark_db.Sizes.at(0.002)
    for case in benchmark_db.cases(sizes):
        assert f'| {case.name} |' in report
    for name in ('user.db', 'cache.db', 'kcpc.db'):
        assert f'| {name} |' in report
    after = [line for line in report.splitlines() if line.startswith('  - after:')]
    assert after
    whole_reads = re.compile(rf'(^|; )SCAN (TABLE )?({GROWING})\b(?! USING COVERING)')
    assert [line for line in after if whole_reads.search(line)] == []
