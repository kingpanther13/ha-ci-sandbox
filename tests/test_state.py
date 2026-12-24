"""Bookkeeping that several threads, processes or requests share."""
import concurrent.futures
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'ha_ci_runner/runner'), str(ROOT / 'client')]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


supervisor = load('supervisor', 'ha_ci_sandbox/supervisor.py')
client = load('ci_runner_request', 'client/ci_runner_request.py')
broker = load('broker', 'ha_ci_runner/runner/main.py')


class Shared(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_a_job_is_not_forgotten_while_another_one_is_settled(self):
        subject = broker.Broker.__new__(broker.Broker)
        subject.owing, subject.owed, subject.owed_file = threading.Lock(), {}, self.folder / 'owed.json'

        def one(number):
            request = {'id': f'id{number}', 'mailbox': 'box'}
            subject.owe(request)
            if number % 2:
                subject.settle(request)
        with concurrent.futures.ThreadPoolExecutor(16) as pool:
            list(pool.map(one, range(200)))
        self.assertEqual(set(json.loads(subject.owed_file.read_text())), {f'id{number}' for number in range(0, 200, 2)})

    def test_an_answer_to_an_earlier_request_does_not_count(self):
        client.save(self.folder / 'mailbox.json', {'id': 'new', 'probe': ''})
        client.save(self.folder / 'reply.json', {'id': 'old', 'state': 'failed'})
        self.assertEqual(client.answer(self.folder, 'reply.json'), {})
        client.save(self.folder / 'reply.json', {'id': 'new', 'state': 'done'})
        self.assertEqual(client.answer(self.folder, 'reply.json')['state'], 'done')

    def test_every_result_name_a_bundle_may_use_is_accepted(self):
        for name in ('a' * 101, 'results.json'):
            self.assertTrue(broker.FILE.fullmatch(name) and client.FILE.fullmatch(name), name)

    def test_a_needed_instance_stays_up_while_the_other_one_starts(self):
        instances = {}
        for plan in ({'instance': 1}, {'instance': 2, 'needs': 1}):
            instances[plan['instance']] = supervisor.Instance(plan, {'idle_minutes': 1}, instances)
        needed, other = instances[1], instances[2]
        needed.state, other.state = 'ready', 'starting'
        needed.last_used = other.last_used = time.monotonic() - 61
        self.assertFalse(needed.unused())
        other.state = 'asleep'
        self.assertTrue(needed.unused())


if __name__ == '__main__':
    unittest.main()
