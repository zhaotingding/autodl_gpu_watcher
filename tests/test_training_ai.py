import json
import yaml
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import requests
from autodl_watcher import ai_credentials
from autodl_watcher.training_ai import AnalysisError, analyze, decode_result, excerpt, save_settings, settings

CONFIG = {"base_url": "https://example.com/v1", "protocol": "responses", "model": "example-model", "service_tier": "flex", "auto_generate": False}
SOURCE = "Epoch 2 Dice=0.81 custom_quality=4.2"
RESULT = {"name": "Dice规则", "rules": [{"format": "text", "template": "Epoch {epoch:number} Dice={dice:number} custom_quality={quality:number}", "phase": "train", "fields": {"epoch": "epoch"}, "metrics": {"Dice": "dice", "质量": "quality"}, "example": SOURCE}]}


def sse(event):
    return b"data: " + json.dumps(event).encode()


def completed():
    return sse({"type": "response.completed", "response": {"status": "completed", "service_tier": "flex", "output": [{"content": [{"type": "output_text", "text": json.dumps(RESULT)}]}]}})


class AIBackendTest(unittest.TestCase):
    def call(self, lines, config=None, code=200, failure=None):
        with patch('autodl_watcher.training_ai.ai_credentials.read',return_value='test-secret-value'), patch('autodl_watcher.training_ai.requests.Session') as factory:
            session=factory.return_value.__enter__.return_value
            response=session.post.return_value.__enter__.return_value
            response.status_code=code
            response.iter_lines.return_value=lines
            if failure:
                session.post.side_effect=failure
            try:
                result=analyze(config or CONFIG,SOURCE)
            finally:
                self.assertEqual(session.post.call_count,1)
            return result,session.post.call_args

    def test_responses_complete_and_no_redirect_or_store(self):
        result,call=self.call([completed()])
        self.assertEqual(result['profile'],RESULT)
        self.assertEqual(result['service_tier'],'flex')
        self.assertEqual(call.kwargs['json']['service_tier'],'flex')
        self.assertEqual(call.kwargs['timeout'],(10,900))
        self.assertFalse(call.kwargs['allow_redirects'])
        self.assertFalse(call.kwargs['json']['store'])
        self.assertTrue(call.kwargs['stream'])
        self.assertNotIn('test-secret-value',json.dumps(call.kwargs['json']))

    def test_chat_stop_and_done_required(self):
        lines=[sse({'choices':[{'index':0,'delta':{'content':json.dumps(RESULT)},'finish_reason':None}]}),sse({'choices':[{'index':0,'delta':{},'finish_reason':'stop'}]}),b'data: [DONE]']
        result,call=self.call(lines,{**CONFIG,'protocol':'chat'})
        self.assertEqual(result['profile'],RESULT)
        self.assertTrue(call.args[0].endswith('/chat/completions'))
        with self.assertRaisesRegex(AnalysisError,'完成标记'):
            self.call(lines[:-1],{**CONFIG,'protocol':'chat'})

    def test_eof_failed_truncated_and_http_error_do_not_retry(self):
        cases=[([],200),([sse({'type':'response.incomplete'})],200),([],429),([],302),([],401)]
        for lines,code in cases:
            with self.subTest(code=code,lines=lines), self.assertRaises(AnalysisError):
                self.call(lines,code=code)
        with self.assertRaisesRegex(AnalysisError,'截断'):
            self.call([sse({'choices':[{'delta':{},'finish_reason':'length'}]})],{**CONFIG,'protocol':'chat'})

    def test_network_error_does_not_expose_secret_or_retry(self):
        with self.assertRaises(AnalysisError) as error:
            self.call([],failure=requests.ConnectionError('Bearer test-secret-value'))
        self.assertNotIn('test-secret-value',str(error.exception))

    def test_missing_key_never_sends(self):
        with patch('autodl_watcher.training_ai.ai_credentials.read',return_value=''),patch('autodl_watcher.training_ai.requests.Session') as factory,self.assertRaisesRegex(AnalysisError,'尚未保存'):
            analyze(CONFIG,SOURCE)
        factory.assert_not_called()

    def test_save_public_settings_without_key_or_msgx_namespace(self):
        with tempfile.TemporaryDirectory() as folder, patch('autodl_watcher.training_ai.ai_credentials.save') as save:
            path=Path(folder)/'ai.yaml'
            save_settings(path,{**CONFIG,'api_key':'not-allowed'},'test-key')
            self.assertEqual(yaml.safe_load(path.read_text()),settings(CONFIG))
            save.assert_called_once_with(CONFIG['base_url'],'test-key')
            self.assertTrue(ai_credentials._target(CONFIG['base_url']).startswith('autodl-watcher/'))
            self.assertNotEqual(ai_credentials._target(CONFIG['base_url']),ai_credentials._target('https://other.example/v1'))

    def test_invalid_profile_rejected_and_no_code_accepted(self):
        with self.assertRaises(ValueError):
            decode_result(json.dumps({'name':'x','rules':[]}),SOURCE)
        with self.assertRaises(ValueError):
            decode_result(json.dumps({**RESULT,'command':'whoami'}),SOURCE)

    def test_empty_ai_rules_build_verified_local_profile_once_and_keep_usage(self):
        from test_training_rules import LINE
        from autodl_watcher.training_rules import parse_rules
        source='TRAIN {"pid":10,"epoch":2,"steps":40,"steps_total":100,"loss":0.1,"custom_quality":0.81}'
        final=sse({'type':'response.completed','response':{'status':'completed','usage':{'input_tokens':6954,'output_tokens':279},
                  'output':[{'content':[{'type':'output_text','text':'{"name":"unknown","rules":[]}'}]}]}})
        with patch('autodl_watcher.training_ai.ai_credentials.read',return_value='test-key'),patch('autodl_watcher.training_ai.requests.Session') as factory:
            response=factory.return_value.__enter__.return_value.post.return_value.__enter__.return_value
            response.status_code=200;response.iter_lines.return_value=[final]
            result=analyze(CONFIG,source,10)
            factory.return_value.__enter__.return_value.post.assert_called_once()
        self.assertEqual(result['rule_origin'],'local')
        self.assertEqual(result['call']['tokens']['input'],6954)
        event=parse_rules(result['profile'],source.replace('40','60').replace('0.81','0.9'),10)[0]
        self.assertEqual(event['step'],60)
        self.assertEqual(event['metrics']['custom_quality'],.9)
        self.assertIn('未自动重试',result['generation_note'])

    def test_standard_and_unknown_returned_tier(self):
        result,call=self.call([completed()],{**CONFIG,'service_tier':'default'})
        self.assertEqual(call.kwargs['json']['service_tier'],'default')
        self.assertEqual(call.kwargs['timeout'],(10,180))
        self.assertEqual(result['service_tier'],'flex')  # 返回等级与请求分开记录。

    def test_manual_log_is_not_silently_truncated_and_common_secrets_hidden(self):
        source='a'*13000+'\napi_key="secret123" password=pwd123 Authorization: Bearer bearer123 sk-somethinglong'
        result=excerpt(source)
        self.assertTrue(result.startswith('a'*13000))
        for secret in ('secret123','pwd123','bearer123','sk-somethinglong'):
            self.assertNotIn(secret,result)
        with self.assertRaises(AnalysisError):
            settings({**CONFIG,'base_url':'https://user:pass@example.com/v1'})

    def test_authorization_schemes_redacted_in_preview_and_both_request_formats(self):
        metrics = "loss=0.25 lr=0.001 acc=0.91"
        source = "\n".join([SOURCE, "Authorization: Basic Zml4dHVyZTpwYXNz",
                            '{"Authorization": "tOkEn fixture-token"}',
                            "authorization=BEARER fixture-bearer", metrics])
        nested = json.dumps({"error": json.dumps({"Authorization": "Basic escaped-fixture", "password": "mock-private"})})
        source += "\n" + nested
        preview = excerpt(source)
        self.assertEqual(preview.count("[已隐藏]"), 5)
        self.assertNotIn("escaped-fixture", preview)
        self.assertNotIn("mock-private", preview)
        self.assertEqual(json.loads(json.loads(preview.splitlines()[-1])["error"])["password"], "[已隐藏]")
        for secret in ("Zml4dHVyZTpwYXNz", "fixture-token", "fixture-bearer"):
            self.assertNotIn(secret, preview)
        self.assertIn(metrics, preview)
        for protocol, field in (("responses", "input"), ("chat", "messages")):
            with self.subTest(protocol=protocol), \
                    patch("autodl_watcher.training_ai.ai_credentials.read", return_value="test-secret-value"), \
                    patch("autodl_watcher.training_ai.requests.Session") as factory:
                post = factory.return_value.__enter__.return_value.post
                post.return_value.__enter__.return_value.status_code = 200
                post.return_value.__enter__.return_value.iter_lines.return_value = (
                    [completed()] if protocol == "responses" else
                    [sse({"choices": [{"delta": {"content": json.dumps(RESULT)}, "finish_reason": "stop"}]}), b"data: [DONE]"])
                analyze({**CONFIG, "protocol": protocol}, source)
                self.assertEqual(post.call_args.kwargs["json"][field][1]["content"], preview)
                post.assert_called_once()

    def test_adjacent_credentials_inside_json_preserve_following_metrics(self):
        message = "Authorization: Basic\tfirst-value\r\nAuthorization: Token second-value\nloss=0.25 lr=0.01"
        encoded = json.dumps({"message": json.dumps({"error": message})})
        restored = json.loads(json.loads(excerpt(encoded))["message"])["error"]
        self.assertEqual(restored, "Authorization: [已隐藏]\r\nAuthorization: [已隐藏]\nloss=0.25 lr=0.01")

    def test_long_log_preserves_earlier_training_examples_in_request(self):
        source = SOURCE + '\n' + 'cache records without training metrics\n' * 1000
        with patch('autodl_watcher.training_ai.ai_credentials.read', return_value='test-secret-value'), \
             patch('autodl_watcher.training_ai.requests.Session') as factory:
            session = factory.return_value.__enter__.return_value
            response = session.post.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_lines.return_value = [completed()]
            value = analyze(CONFIG, source)
        sent = session.post.call_args.kwargs['json']['input'][1]['content']
        self.assertEqual(sent, source)
        self.assertEqual(value['profile'], RESULT)
        self.assertGreater(len(sent), 12000)

    def test_configurable_input_budget_rejects_before_key_read_or_paid_request(self):
        with patch('autodl_watcher.training_ai.ai_credentials.read') as key, \
             patch('autodl_watcher.training_ai.requests.Session') as network:
            with self.assertRaisesRegex(AnalysisError, '超过本次上限'):
                analyze({**CONFIG, 'max_log_chars': 1000}, 'x' * 1001)
        key.assert_not_called()
        network.assert_not_called()
        self.assertEqual(settings({**CONFIG, 'max_log_chars': '300000'})['max_log_chars'], 300000)


if __name__=='__main__':
    unittest.main()
