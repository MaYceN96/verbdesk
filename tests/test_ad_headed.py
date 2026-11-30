"""Explicit foreground permission must reach the real CLI."""
import unittest
from dv.providers.ad import AgentDesktopProvider


class TestHeadedCli(unittest.TestCase):
    def test_headed_flag_reaches_all_physical_commands(self):
        samples = [
            ('double_click', {'_handle':'@s1:e1'}),
            ('right_click', {'_handle':'@s1:e1'}),
            ('hover', {'_handle':'@s1:e1'}),
            ('drag', {'from_x':1,'from_y':2,'to_x':3,'to_y':4}),
            ('click_at', {'x':1,'y':2}),
        ]
        for verb,args in samples:
            with self.subTest(verb=verb):
                provider=AgentDesktopProvider('unused.exe',headed=True)
                calls=[]
                def run(argv, timeout_s=None):
                    calls.append(list(argv))
                    return {'ok':True,'data':{}}
                provider.run_json=run
                self.assertTrue(provider.call(verb,args).ok)
                self.assertEqual(len(calls),1)
                self.assertEqual(calls[0].count('--headed'),1)

    def test_default_headless_never_adds_flag(self):
        provider=AgentDesktopProvider('unused.exe',headed=False)
        calls=[]
        def run(argv, timeout_s=None):
            calls.append(argv)
            return {'ok':True,'data':{}}
        provider.run_json=run
        provider.call('wait',{'timeout_ms':1})
        self.assertEqual(calls,[['wait','1']])

if __name__=='__main__':
    unittest.main()
