"""Seeded, explicitly gated detached-run action schedules."""

import asyncio
import random

import pytest

from src import agent_runs
from tests.helpers.agent_runs_harness import DONE, completed, event, managed_runs


SEEDS = [7, 23, 101, 991]


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", SEEDS)
async def test_seeded_start_stop_replace_and_replay_stress(monkeypatch, seed):
    async with managed_runs(monkeypatch) as h:
        monkeypatch.setattr(agent_runs, "_EVICT_GRACE_S", 0)
        rng = random.Random(seed)
        all_run_ids = set()

        async def exercise_session(trial, session_number, mode, reader_count):
            session = f"stress-{seed}-{trial}-{session_number}"
            action_rng = random.Random(seed * 10_007 + trial * 101 + session_number)
            runs_and_expected = []

            async def start_run(run_number, count, finish_normally):
                base = seed * 1_000_000 + trial * 10_000 + session_number * 1_000 + run_number * 100
                gates = [asyncio.Event() for _ in range(count)]
                published = [asyncio.Event() for _ in range(count)]

                async def source():
                    for offset, gate in enumerate(gates):
                        await gate.wait()
                        yield event(base + offset)
                        published[offset].set()
                    if finish_normally:
                        yield DONE
                    else:
                        await asyncio.Event().wait()

                run = h.start(source(), session)
                assert run.run_id not in all_run_ids
                all_run_ids.add(run.run_id)
                expected = [event(base + offset) for offset in range(count)]
                if finish_normally:
                    expected.append(DONE)
                gates[0].set()
                await published[0].wait()
                return run, gates, published, expected

            async def readers_for(run, expected_first, number):
                joined = asyncio.Event()
                firsts = set()

                async def reader(reader_number):
                    result = []
                    async for item in agent_runs.subscribe(session, run):
                        result.append(item)
                        if item == expected_first:
                            firsts.add(reader_number)
                            if len(firsts) == number:
                                joined.set()
                    return result

                tasks = [h.task(reader(index)) for index in range(number)]
                await joined.wait()
                return tasks

            # Each of ten trials runs two isolated sessions, with at most two
            # readers per session and four live readers across both sessions.
            first_count = action_rng.randint(1, 2)
            first, gates, published, expected_first_full = await start_run(0, first_count, mode == "complete")
            first_expected = expected_first_full
            first_readers = await readers_for(first, first_expected[0], reader_count)

            if mode == "complete":
                for index in range(1, first_count):
                    gates[index].set()
                    await published[index].wait()
                await completed(first.task)
                first_expected = expected_first_full
            else:
                # Publish the remaining partial events before the seeded stop
                # or replacement action. No wall-clock polling is involved.
                for index in range(1, first_count):
                    gates[index].set()
                    await published[index].wait()
                if mode == "stop":
                    assert agent_runs.stop(session, first.run_id)
                else:
                    second_count = action_rng.randint(1, 2)
                    second, second_gates, second_published, second_expected = await start_run(1, second_count, True)
                    await completed(first.task)
                    observed_first = await asyncio.gather(*first_readers)
                    assert observed_first == [first_expected] * reader_count
                    # Keep exact expectations independent of either run's
                    # replay buffer and exercise a fresh reader group.
                    replacement_readers = await readers_for(second, second_expected[0], reader_count)
                    for index in range(1, second_count):
                        second_gates[index].set()
                        await second_published[index].wait()
                    await completed(second.task)
                    observed = await asyncio.gather(*replacement_readers)
                    assert observed == [second_expected] * reader_count
                    runs_and_expected.append((second, second_expected))

            if mode == "stop":
                await completed(first.task)

            if mode != "replace":
                observed_first = await asyncio.gather(*first_readers)
                assert observed_first == [first_expected] * reader_count
            if mode != "complete":
                assert DONE not in first_expected
                assert first.status == "stopped"
            else:
                assert first_expected.count(DONE) == 1
                assert first.status == "done"
            runs_and_expected.append((first, first_expected))

            if mode != "replace":
                second_count = action_rng.randint(1, 2)
                second, second_gates, second_published, second_expected = await start_run(1, second_count, True)
                second_readers = await readers_for(second, second_expected[0], reader_count)
                for index in range(1, second_count):
                    second_gates[index].set()
                    await second_published[index].wait()
                await completed(second.task)
                observed = await asyncio.gather(*second_readers)
                assert observed == [second_expected] * reader_count
                assert second_expected.count(DONE) == 1
                assert second.status == "done"
                runs_and_expected.append((second, second_expected))

            for run, _ in runs_and_expected:
                assert run.task.done()
                assert not run.subscribers
                if agent_runs._RUNS.get(session) is run and run.evict_task is None:
                    agent_runs._schedule_evict(session, run)
                if run.evict_task is not None:
                    await completed(run.evict_task)

        for trial in range(10):
            first_run_index = len(h.runs)
            modes = [rng.choice(("replace", "stop", "complete")) for _ in range(2)]
            if "replace" not in modes:
                modes[0] = "replace"
            reader_counts = [rng.randint(1, 2), rng.randint(1, 2)]
            tasks = [
                h.task(exercise_session(trial, number, modes[number], reader_counts[number]))
                for number in range(2)
            ]
            await asyncio.gather(*(completed(task) for task in tasks))
            assert sum(len(run.buffer) for run, _ in h.runs[first_run_index:]) <= 12

        assert not agent_runs._RUNS
        assert all(run.task.done() for run, _ in h.runs)
        assert all(not run.subscribers for run, _ in h.runs)
