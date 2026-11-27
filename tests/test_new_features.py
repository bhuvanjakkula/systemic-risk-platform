import os
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from tests import test_auth


class NewFeaturesTests(unittest.TestCase):
    setUp = test_auth.AuthTests.setUp
    tearDown = test_auth.AuthTests.tearDown

    def test_live_stripe_links_and_support_email(self):
        expected_links = {
            'professional': (999, 'https://buy.stripe.com/fZucMX69o6lT8H5fMO2oE10'),
            'bank': (4999, 'https://buy.stripe.com/3cI3cnbtIdOl2iH9oq2oE0Z'),
            'enterprise': (9999, 'https://buy.stripe.com/14A00b41g6lTf5t0RU2oE0Y'),
        }
        catalog = self.client.get('/plans/catalog').json()
        for plan in catalog['plans']:
            price, link = expected_links[plan['id']]
            self.assertEqual(plan['monthly_price_usd'], price)
            self.assertEqual(plan['stripe_payment_link'], link)

        plans_html = self.client.get('/plans').text
        for _, link in expected_links.values():
            self.assertIn(link, plans_html)
        self.assertIn('contact@apolloaiglobalcompany.com', plans_html)

        signin_html = self.client.get('/signin').text
        self.assertIn('contact@apolloaiglobalcompany.com', signin_html)
        self.assertNotIn('bjtmusic12@gmail.com', signin_html)
        self.assertIn('Forgot password?', signin_html)

        reset_html = self.client.get('/reset-password').text
        self.assertIn('New Password', reset_html)
        self.assertIn('Confirmation Password', reset_html)
        self.assertIn('contact@apolloaiglobalcompany.com', reset_html)

    def test_forgot_and_reset_password_full_flow(self):
        email = 'risk.analyst@example.com'
        old_pw = 'Original-Password-12345!'
        new_pw = 'Updated-Secure-Password-99!'

        # Unregistered email returns 404
        r_missing = self.client.post('/auth/forgot-password', json={'email': 'nobody@example.com'})
        self.assertEqual(r_missing.status_code, 404)

        # Sign up with email
        r_up = self.client.post('/auth/signup', json={'email': email, 'password': old_pw})
        self.assertEqual(r_up.status_code, 201)
        self.assertEqual(self.client.get('/auth/me').status_code, 200)

        # Request forgot password link
        r_forgot = self.client.post('/auth/forgot-password', json={'email': email.upper()})
        self.assertEqual(r_forgot.status_code, 200)
        body = r_forgot.json()
        self.assertTrue(body['ok'])
        self.assertIn('/reset-password?token=', body['reset_link'])
        token = parse_qs(urlparse(body['reset_link']).query)['token'][0]

        # Verify token endpoint
        r_ver = self.client.get('/auth/reset-password/verify', params={'token': token})
        self.assertEqual(r_ver.status_code, 200)
        self.assertEqual(r_ver.json(), {'valid': True, 'email': email})

        # Mismatched passwords fail
        r_bad = self.client.post('/auth/reset-password', json={
            'token': token, 'new_password': new_pw, 'confirm_password': 'Different-Password-123!'
        })
        self.assertEqual(r_bad.status_code, 422)

        # Valid reset updates password & revokes old sessions
        r_ok = self.client.post('/auth/reset-password', json={
            'token': token, 'new_password': new_pw, 'confirm_password': new_pw
        })
        self.assertEqual(r_ok.status_code, 200)
        self.assertTrue(r_ok.json()['ok'])

        # Old session is revoked
        self.assertEqual(self.client.get('/auth/me').status_code, 401)

        # Token cannot be reused
        self.assertEqual(self.client.get('/auth/reset-password/verify', params={'token': token}).status_code, 400)
        self.assertEqual(self.client.post('/auth/reset-password', json={
            'token': token, 'new_password': new_pw, 'confirm_password': new_pw
        }).status_code, 400)

        # Old password rejected, new password works
        self.assertEqual(self.client.post('/auth/signin', json={'email': email, 'password': old_pw}).status_code, 401)
        self.assertEqual(self.client.post('/auth/signin', json={'email': email, 'password': new_pw}).status_code, 200)

    def test_forgot_password_works_on_ephemeral_vercel_serverless(self):
        email = 'techbhuvanj@gmail.com'
        new_pw = 'Cloud-Recovered-Pass-2026!'
        with patch.dict(os.environ, {'VERCEL': '1'}):
            r_forgot = self.client.post('/auth/forgot-password', json={'email': email})
            self.assertEqual(r_forgot.status_code, 200)
            token = parse_qs(urlparse(r_forgot.json()['reset_link']).query)['token'][0]
            self.assertEqual(self.client.get('/auth/reset-password/verify', params={'token': token}).status_code, 200)
            r_reset = self.client.post('/auth/reset-password', json={
                'token': token, 'new_password': new_pw, 'confirm_password': new_pw
            })
            self.assertEqual(r_reset.status_code, 200)
            # User can immediately sign in with their newly set password
            self.assertEqual(self.client.post('/auth/signin', json={'email': email, 'password': new_pw}).status_code, 200)

    def test_advanced_technologies_endpoints(self):
        # Require auth
        self.assertEqual(self.client.post('/advanced/network', json={}).status_code, 401)

        # Sign up and choose enterprise plan
        self.client.post('/auth/signup', json={'email': 'quant@example.com', 'password': self.creds['password']})
        self.client.post('/plans/select', json={'plan_id': 'enterprise'})

        # 1. Contagion network
        net = self.client.post('/advanced/network', json={'initial_failed': ['B01'], 'lgd': 0.5, 'stressed': True})
        self.assertEqual(net.status_code, 200)
        net_d = net.json()
        self.assertEqual(len(net_d['nodes']), 5)
        self.assertGreater(len(net_d['edges']), 0)
        self.assertEqual(self.client.post('/advanced/network', json={'initial_failed': ['NOPE']}).status_code, 404)

        # 2. Monte Carlo VaR/CVaR
        mc = self.client.post('/advanced/monte-carlo', json={'iterations': 500, 'correlation': 0.5, 'lgd': 0.45})
        self.assertEqual(mc.status_code, 200)
        mc_d = mc.json()
        self.assertGreaterEqual(mc_d['metrics']['var_99'], mc_d['metrics']['var_95'])
        self.assertGreaterEqual(mc_d['metrics']['cvar_99'], mc_d['metrics']['var_99'])
        self.assertEqual(len(mc_d['histogram']), 12)
        self.assertEqual(len(mc_d['bank_distress']), 5)

        # 3. Multi-regime Macro Stress Suite
        stress = self.client.post('/advanced/stress-suite', json={'seed': 7})
        self.assertEqual(stress.status_code, 200)
        st_d = stress.json()
        self.assertEqual(len(st_d['regimes']), 5)
        self.assertTrue(len(st_d['playbooks']) >= 1)

        # 4. Solvency + Ledger explorer
        sol = self.client.post('/solvency/B01')
        self.assertEqual(sol.status_code, 200)
        led = self.client.get('/advanced/ledger')
        self.assertEqual(led.status_code, 200)
        self.assertTrue(led.json()['chain_valid'])
        self.assertGreaterEqual(led.json()['height'], 2)

        # Dashboard HTML contains all advanced tabs & support email
        dash_html = self.client.get('/dashboard').text
        for label in ['Contagion network', 'Monte Carlo VaR', 'Macro stress suite', 'ZK-Lite ledger', 'contact@apolloaiglobalcompany.com']:
            self.assertIn(label, dash_html)


if __name__ == '__main__':
    unittest.main()
