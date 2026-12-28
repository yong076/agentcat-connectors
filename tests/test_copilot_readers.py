"""Synthetic Copilot event accounting, with no vendor transcripts."""
import importlib.util
import json
import os
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch

from sandbox import redirect_module_paths, restore_module_paths

LOADER = SourceFileLoader('copilot_readers', str(Path(__file__).resolve().parents[1] / 'bin/agentcat'))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
app = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(app)


def event(kind, **data):
    return {'type': kind, 'timestamp': '2026-01-02T03:04:05Z', 'data': data}


def usage(input_tokens=100, output=20, read=30, write=10, reasoning=5):
    return dict(inputTokens=input_tokens, outputTokens=output, cacheReadTokens=read,
                cacheWriteTokens=write, reasoningTokens=reasoning)


def shutdown(**models):
    return event('session.shutdown', modelMetrics={model: {'usage': values} for model, values in models.items()})


class CopilotReadersTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        originals = redirect_module_paths(app, root, root / '.agentcat')
        self.addCleanup(restore_module_paths, app, originals)
        self.path = root / 'events.jsonl'

    def parse(self, records):
        self.path.write_text('\n'.join(json.dumps(row) for row in records))
        result = app.empty_provider_usage()
        count = app.parse_copilot_legacy_file(self.path, result)
        return count, result

    def assert_tokens(self, result, total=120, input_tokens=60, output=20, read=30, write=10):
        self.assertEqual(result['tokens']['all'], total)
        for field, expected in [('inputTokens', input_tokens), ('outputTokens', output),
                                ('cacheReadInputTokens', read), ('cacheCreationInputTokens', write)]:
            self.assertEqual(result['tokens'].get(field, 0), expected)

    def test_assistant_usage_only_deduplicates_calls(self):
        row = event('assistant.usage', model='test-model', apiCallId='one', **usage())
        count, result = self.parse([row, row, event('assistant.message', outputTokens=20)])
        self.assertEqual(count, 1)
        self.assert_tokens(result)
        self.assertIn('test-model', result['models'])

    def test_reported_model_call_shape_and_duplicate_id(self):
        row = event('model.model_call_success', callId='one', responseUsage={
            'prompt_tokens': 100, 'completion_tokens': 20,
            'prompt_tokens_details': {'cached_tokens': 30, 'cache_creation_tokens': 10},
            'completion_tokens_details': {'reasoning_tokens': 5}})
        count, result = self.parse([event('session.model_change', newModel='tracked'), row, row])
        self.assertEqual(count, 1)
        self.assert_tokens(result)
        self.assertIn('tracked', result['models'])

    def test_one_per_call_source_wins_within_a_segment(self):
        count, result = self.parse([
            event('model.model_call_success', responseUsage={'prompt_tokens': 900}),
            event('assistant.usage', model='chosen', **usage()),
            event('assistant.message', model='chosen', outputTokens=20), shutdown(chosen=usage())])
        self.assertEqual(count, 1)
        self.assert_tokens(result)
        self.assertEqual(set(result['models']), {'chosen'})

    def test_auxiliary_call_and_main_summary_both_count(self):
        call = event('model.model_call_success', model='aux', callId='one',
                     responseUsage={'prompt_tokens': 10, 'completion_tokens': 2})
        count, result = self.parse([call, call, shutdown(main=usage())])
        self.assertEqual(count, 2)
        self.assertEqual(set(result['models']), {'main', 'aux'})
        self.assert_tokens(result, 132, 70, 22)

    def test_same_model_is_counted_once_when_calls_and_summary_overlap(self):
        for call in [event('assistant.usage', model='main', inputTokens=9),
                     event('model.model_call_success', model='main', responseUsage={'prompt_tokens': 9})]:
            with self.subTest(kind=call['type']):
                # The call keeps its own row; the summary adds only what it has beyond it.
                count, result = self.parse([call, shutdown(main=usage())])
                self.assertEqual(count, 2)
                self.assert_tokens(result)

    def test_logged_calls_keep_their_time_and_the_summary_adds_the_rest_at_shutdown(self):
        call = {'type': 'assistant.usage', 'timestamp': '2026-01-02T01:00:00Z',
                'data': dict(model='main', apiCallId='one', inputTokens=40, outputTokens=5)}
        records = app.copilot_usage_records([call, shutdown(main=usage())])
        self.assertEqual([(model, when.strftime('%H:%M')) for model, _, when in records],
                         [('main', '01:00'), ('main', '03:04')])
        self.assertEqual(sum(sum(metrics.values()) for _, metrics, _ in records), 120)

    def test_fully_logged_model_gets_nothing_extra_from_its_summary(self):
        calls = [{'type': 'assistant.usage', 'timestamp': '2026-01-02T0%d:00:00Z' % hour,
                  'data': dict(model='main', apiCallId=str(hour), inputTokens=50, outputTokens=10,
                               cacheReadTokens=15, cacheWriteTokens=5)} for hour in (1, 2)]
        records = app.copilot_usage_records(calls + [shutdown(main=usage())])
        self.assertEqual([when.strftime('%H:%M') for _, _, when in records], ['01:00', '02:00'])
        self.assertEqual(sum(sum(metrics.values()) for _, metrics, _ in records), 120)

    def test_identical_shutdowns_count_once(self):
        summary = shutdown(main=usage())
        count, result = self.parse([summary, summary])
        self.assertEqual(count, 1)
        self.assert_tokens(result)

    def test_resumed_shutdown_adds_only_growth(self):
        count, result = self.parse([shutdown(main=usage()), event('session.resume'),
                                    shutdown(main=usage(200, 30))])
        self.assertEqual(count, 2)
        self.assert_tokens(result, 230, 160, 30)

    def test_calls_without_shutdown_metrics_keep_source_priority(self):
        count, result = self.parse([
            event('model.model_call_success', model='m', responseUsage={'prompt_tokens': 9}),
            event('assistant.usage', model='m', **usage()),
            event('assistant.message', model='m', outputTokens=8), event('session.shutdown')])
        self.assertEqual(count, 1)
        self.assert_tokens(result)

    def test_unlabelled_call_does_not_override_labelled_summary(self):
        count, result = self.parse([event('model.model_call_success', responseUsage={'completion_tokens': 7}),
                                    shutdown(other=usage())])
        self.assertEqual(count, 1)
        self.assertEqual(set(result['models']), {'other'})
        self.assert_tokens(result)

    def test_unlabelled_call_counts_while_its_run_has_no_summary(self):
        # Nothing says a summary will ever hold it, so a labelled call later in
        # the same open run must not drop it.
        count, result = self.parse([
            event('model.model_call_success', callId='one', responseUsage={'prompt_tokens': 500}),
            event('session.model_change', newModel='m'),
            event('model.model_call_success', callId='two', responseUsage={'prompt_tokens': 100})])
        self.assertEqual(count, 2)
        self.assertEqual(result['tokens']['all'], 600)

    def test_auxiliary_call_under_the_selected_models_label_keeps_the_summary_total(self):
        # An auxiliary call can carry no model of its own and inherit the label
        # of the selected one. Its row stays; the summary adds only the rest.
        count, result = self.parse([
            event('session.model_change', newModel='main'),
            event('model.model_call_success', callId='one', responseUsage={'prompt_tokens': 10, 'completion_tokens': 2}),
            shutdown(main=usage())])
        self.assertEqual(count, 2)
        self.assertEqual(set(result['models']), {'main'})
        self.assert_tokens(result)

    def test_logged_call_is_labelled_by_its_own_model_not_the_selected_one(self):
        # Shape of the CLI's own log: the call names its model under modelCall,
        # while the session label still says the selected model.
        count, result = self.parse([
            event('session.model_change', newModel='main'),
            event('model.model_call_success', callId='one', modelCall={'model': 'aux', 'api_endpoint': '/responses'},
                  responseUsage={'prompt_tokens': 10, 'completion_tokens': 2}),
            shutdown(main=usage())])
        self.assertEqual(count, 2)
        self.assertEqual(set(result['models']), {'main', 'aux'})
        # The selected model keeps its whole summary: nothing of the auxiliary call is taken from it.
        self.assert_tokens(result, 132, 70, 22)

    def test_message_counts_never_add_to_a_run_that_has_calls_or_a_summary(self):
        # A message carries only the label of the last model any event named,
        # so its output count would repeat usage the summary already holds.
        message = event('assistant.message', model='other', outputTokens=50)
        count, result = self.parse([message, shutdown(main=usage())])
        self.assertEqual(count, 1)
        self.assertEqual(set(result['models']), {'main'})
        self.assert_tokens(result)
        call = event('model.model_call_success', model='aux', callId='one',
                     responseUsage={'prompt_tokens': 10, 'completion_tokens': 2})
        count, result = self.parse([call, event('assistant.message', model='other', outputTokens=50)])
        self.assertEqual(count, 1)
        self.assertEqual(set(result['models']), {'aux'})
        self.assertEqual(result['tokens']['all'], 12)

    def test_calls_logged_before_a_crash_and_the_summary_after_a_resume_both_count(self):
        call = event('model.model_call_success', model='aux', callId='one',
                     responseUsage={'prompt_tokens': 10, 'completion_tokens': 2})
        count, result = self.parse([call, event('session.resume'), shutdown(main=usage())])
        self.assertEqual(count, 2)
        self.assertEqual(set(result['models']), {'main', 'aux'})
        self.assert_tokens(result, 132, 70, 22)

    def test_partial_summary_keeps_fallback_baselines_and_zero_delta_coverage(self):
        count, result = self.parse([
            event('assistant.usage', model='a', **usage()),
            event('model.model_call_success', model='b', responseUsage={'prompt_tokens': 9}),
            event('assistant.message', model='c', outputTokens=8), shutdown(main=usage()),
            event('assistant.usage', model='main', inputTokens=10),
            shutdown(main=usage(), a=usage(), b=usage(9, 0, 0, 0), c=usage(0, 8, 0, 0))])
        # First run: a's logged call and main's summary. b comes from the other
        # per-call source and c from a message count, so neither is booked yet.
        # Second run: main's logged call, then b and c from their summaries;
        # a's summary adds nothing, its baseline already holds the call.
        self.assertEqual(count, 5)
        self.assert_tokens(result, 267, 139, 48, 60, 20)

    def test_zero_per_call_usage_does_not_suppress_real_sources(self):
        zero = event('assistant.usage', inputTokens=0)
        for records, total in [([zero, event('model.model_call_success', responseUsage={'completion_tokens': 7})], 7),
                               ([zero, event('assistant.message', model='m', outputTokens=8)], 8),
                               ([zero, shutdown(m=usage())], 120)]:
            self.assertEqual(self.parse(records)[1]['tokens']['all'], total)

    def test_source_selection_changes_at_shutdown(self):
        call = event('assistant.usage', model='m', apiCallId='one', **usage(1000, 100, 0, 0))
        # First run 1100; cumulative second shutdown adds 4000 input + 200 output.
        records = [call, shutdown(m=usage(1000, 100, 0, 0)),
                   event('session.resume'), shutdown(m=usage(5000, 300, 0, 0))]
        self.assertEqual(self.parse(records)[1]['tokens']['all'], 5300)
        # A smaller independent run contributes 40 + 10 after the first 1100.
        records[-1] = shutdown(m=usage(40, 10, 0, 0))
        self.assertEqual(self.parse(records)[1]['tokens']['all'], 1150)
        self.assertEqual(self.parse([shutdown(m=usage(1000, 100, 0, 0)), call])[1]['tokens']['all'], 2200)

    def test_missing_shutdown_metrics_retain_counted_call_baseline(self):
        call = event('assistant.usage', model='m', apiCallId='one', **usage(1000, 100, 0, 0))
        records = [call, event('session.shutdown'), shutdown(m=usage(1500, 150, 0, 0))]
        self.assertEqual(self.parse(records)[1]['tokens']['all'], 1650)

    def test_empty_shutdown_preserves_segment_message_fallback(self):
        _, result = self.parse([shutdown(model=usage()), event('assistant.message', model='model', outputTokens=8),
                                event('session.shutdown'), event('assistant.message', outputTokens=7)])
        self.assert_tokens(result, 135, 60, 35, 30, 10)

    def test_message_fallback_advances_shutdown_output_baseline(self):
        for empty in [event('session.shutdown'), shutdown()]:
            _, result = self.parse([
                event('assistant.message', model='m', outputTokens=500), empty,
                event('assistant.message', model='m', outputTokens=300),
                shutdown(m=usage(9000, 800, 8000, 0))])
            self.assert_tokens(result, 9800, 1000, 800, 8000, 0)

    def test_shutdown_cache_subset_uses_raw_values_and_bounds_deltas(self):
        _, result = self.parse([shutdown(m=usage(1000, 100, 0, 0)),
                                shutdown(m=usage(100000, 2000, 99500, 0))])
        # Input delta 99000 includes min(99500, 99000) cached tokens;
        # output delta 1900 plus the first 1100 gives 102000, not 201500.
        self.assert_tokens(result, 1100 + 99000 + 1900, 1000, 2000, 99000, 0)
        self.assertLessEqual(result['tokens']['all'], 103100)

    def test_unconfirmed_baseline_shrink_does_not_rebook_crashed_runs(self):
        records = [event('assistant.usage', model='a', **usage(1000, 500, 0, 500)),
                   event('session.resume'),
                   event('assistant.usage', model='a', **usage(1000, 50, 0, 1000)),
                   event('assistant.usage', model='b', **usage(0, 500, 0, 0)),
                   event('assistant.usage', model='a', **usage(10, 0, 5, 5)),
                   event('session.shutdown'), event('session.resume'),
                   shutdown(a=usage(1010, 50, 5, 1005), b=usage(0, 500, 0, 0))]
        # The summary omits the first crashed run; all 3060 tokens were counted
        # from calls already. Inferred baseline shrinkage adds no new usage.
        self.assertEqual(self.parse(records)[1]['tokens']['all'], 3060)

    def test_unknown_model_and_calls_without_ids(self):
        count, result = self.parse([event('assistant.usage', **usage()), event('assistant.usage', **usage())])
        self.assertEqual(count, 2)
        self.assert_tokens(result, 240, 120, 40, 60, 20)
        self.assertIn('copilot-auto', result['models'])

    def test_shutdown_with_trailing_in_progress_output(self):
        count, result = self.parse([event('session.model_change', newModel='test-model'),
                                    event('assistant.message', outputTokens=20),
                                    shutdown(**{'test-model': usage()}), event('assistant.message', outputTokens=7)])
        self.assertEqual(count, 2)
        self.assert_tokens(result, 127, 60, 27, 30, 10)

    def test_cumulative_shutdowns(self):
        count, result = self.parse([shutdown(model=usage()), shutdown(model=usage(150, 35, 40, 15, 7))])
        self.assertEqual(count, 2)
        self.assert_tokens(result, 185, 95, 35, 40, 15)

    def test_per_run_shutdowns(self):
        count, result = self.parse([shutdown(model=usage()), shutdown(model=usage(50, 10, 10, 5, 2))])
        self.assertEqual(count, 2)
        self.assert_tokens(result, 180, 95, 30, 40, 15)

    def test_shutdown_delta_is_per_field_and_retains_absent_models(self):
        _, result = self.parse([shutdown(a=usage(1000, 500, 0, 0)), shutdown(a=usage(400, 800, 0, 0))])
        self.assert_tokens(result, 2200, 1400, 800, 0, 0)
        records = [shutdown(a=usage(1000, 100, 0, 0), b=usage(500, 50, 0, 0)),
                   shutdown(a=usage(1200, 120, 0, 0)),
                   shutdown(a=usage(1300, 130, 0, 0), b=usage(500, 50, 0, 0))]
        self.assertEqual(self.parse(records)[1]['tokens']['all'], 1980)
        self.assertEqual(app.reflect_parse_copilot_session(self.path)['tokens'], 1980)

    def test_legacy_output_only_is_unchanged(self):
        count, result = self.parse([event('assistant.message', outputTokens=99),
                                    event('session.model_change', newModel='old-model'),
                                    event('assistant.message', outputTokens=7)])
        self.assertEqual(count, 1)
        self.assertEqual(result['tokens']['all'], 7)

    def test_subset_bounds_and_separate_cache_classes(self):
        for values, expected in [(usage(100, 20, 80, 50), (120, 0, 20, 80, 20)),
                                 (usage(10, 20, 30, 5), (65, 10, 20, 30, 5))]:
            with self.subTest(values=values):
                _, result = self.parse([event('assistant.usage', **values)])
                self.assert_tokens(result, *expected)

    def test_usage_timestamp_and_mtime_fallback(self):
        row = event('assistant.usage', **usage())
        self.parse([row])
        with patch.object(app, 'add_usage_metrics', return_value=True) as add:
            app.parse_copilot_legacy_file(self.path, app.empty_provider_usage())
        self.assertEqual(add.call_args.args[3].isoformat(), '2026-01-02T03:04:05+00:00')
        row.pop('timestamp')
        self.parse([row])
        os.utime(self.path, (1700000000, 1700000000))
        with patch.object(app, 'add_usage_metrics', return_value=True) as add:
            app.parse_copilot_legacy_file(self.path, app.empty_provider_usage())
        self.assertEqual(add.call_args.args[3].timestamp(), 1700000000)

    def test_reflect_preserves_separate_cache_accounting_and_deduplicates(self):
        row = event('assistant.usage', apiCallId='same', model='test-model', **usage())
        self.parse([row, row, shutdown(model=usage(500))])
        self.assertEqual(app.reflect_parse_copilot_session(self.path)['tokens'], 160)
        self.parse([shutdown(model=usage()), shutdown(model=usage(150, 35, 40, 15, 7)),
                    event('assistant.message', model='model', outputTokens=7)])
        self.assertEqual(app.reflect_parse_copilot_session(self.path)['tokens'], 240)
        self.parse([shutdown(model=usage(1000, 30, 600, 0))])
        self.assertEqual(app.reflect_parse_copilot_session(self.path)['tokens'], 1630)
        self.parse([shutdown(model=usage(1000, 500, 0, 0)), shutdown(model=usage(400, 800, 0, 0))])
        self.assertEqual(app.reflect_parse_copilot_session(self.path)['tokens'], 2200)
