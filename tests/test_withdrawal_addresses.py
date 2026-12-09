import hashlib
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from mini_core.withdrawal_addresses import (ADDRESS_GROUPS, BITCOIN_ALPHABET, XRP_ALPHABET,
                                           base58check, checksum_evm, generate_address, generate_addresses)


def decode_base58(value, alphabet):
    number = 0
    for char in value:
        number = number * 58 + alphabet.index(char)
    raw = number.to_bytes((number.bit_length() + 7) // 8, 'big')
    return b'\0' * (len(value) - len(value.lstrip(alphabet[0]))) + raw


class AddressTests(unittest.TestCase):
    def test_tron_documented_hex_to_base58_vector(self):
        self.assertEqual(base58check(bytes.fromhex('415CBDD86A2FA8DC4BDDD8A8F69DBA48572EEC07FB')),
                         'TJRabPrwbZy45sbavfcjinPJC18kjpRTv8')

    def test_bitcoin_genesis_and_xrpl_sdk_vectors(self):
        self.assertEqual(base58check(bytes.fromhex('0062e907b15cbf27d5425399ebf6f0fb50ebb88f18')),
                         '1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa')
        self.assertEqual(base58check(bytes.fromhex('00BA8E78626EE42C41B46D46C3048DF3A1C3C87072'), XRP_ALPHABET),
                         'rJrRMgiRgrU6hDF4pgu5DXQdWyPbY35ErN')

    def test_erc55_official_mixed_and_single_case_vectors(self):
        for value in (
            '0x52908400098527886E0F7030069857D2E4169EE7',
            '0x8617E340B3D01FA5F11F306F4090FD50E238070D',
            '0xde709f2102306220921060314715629080e2fb77',
            '0x27b1fdb04752bbc536007a920d24acb045561c26',
            '0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed',
            '0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359',
            '0xdbF03B407c01E7cD3CBea99509d93f8DDDC8C6FB',
            '0xD1220A0cf47c7B9Be7A2E6BA89F429762e7b9aDb',
        ):
            with self.subTest(value=value):
                self.assertEqual(checksum_evm(bytes.fromhex(value[2:])), value)

    def test_random_fixtures_have_valid_payloads_and_checksums(self):
        for _ in range(50):
            values = generate_addresses()
            self.assertEqual(set(values), {'tron', 'evm', 'btc', 'xrp'})
            self.assertRegex(values['tron'], r'^T[1-9A-HJ-NP-Za-km-z]{33}$')
            self.assertRegex(values['btc'], r'^1[1-9A-HJ-NP-Za-km-z]{25,33}$')
            self.assertRegex(values['xrp'], r'^r[1-9A-HJ-NP-Za-km-z]{24,34}$')
            self.assertRegex(values['evm'], r'^0x[0-9a-fA-F]{40}$')
            for key, prefix, alphabet in (('tron', 65, BITCOIN_ALPHABET), ('btc', 0, BITCOIN_ALPHABET), ('xrp', 0, XRP_ALPHABET)):
                decoded = decode_base58(values[key], alphabet)
                self.assertEqual(len(decoded), 25)
                self.assertEqual(decoded[0], prefix)
                expected = hashlib.sha256(hashlib.sha256(decoded[:-4]).digest()).digest()[:4]
                self.assertEqual(decoded[-4:], expected)
        self.assertNotEqual(generate_addresses(), generate_addresses())

    def test_unsupported_type_and_wrong_evm_length_fail(self):
        with self.assertRaises(ValueError):
            generate_address('unsupported')
        with self.assertRaises(ValueError):
            checksum_evm(b'bad')


class AddressGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_shared_mode_generates_and_copies_without_worker_or_backend(self):
        import main
        window = main.Window()
        try:
            window.project.setCurrentIndex(window.project.findData('shared'))
            self.assertEqual(window.task.currentData(), 'address_generator')
            self.assertEqual(window.task.count(), 1)
            for widget in (window.env, window.mode, window.account, window.count, window.table, window.log):
                self.assertTrue(widget.isHidden())
            self.assertFalse(window.address_generator.copy_all.isEnabled())
            with patch('main.QProcess') as process, patch('requests.Session.request') as network:
                window.start.click()
                process.assert_not_called()
                network.assert_not_called()
            self.assertIsNone(window.process)
            panel = window.address_generator
            self.assertIs(panel.actions.itemAt(0).widget(), window.start)
            self.assertIs(panel.actions.itemAt(1).widget(), panel.copy_all)
            self.assertEqual(panel.notice.text(), '')
            for group in ADDRESS_GROUPS:
                self.assertTrue(panel.fields[group.key].isReadOnly())
                self.assertTrue(panel.fields[group.key].text())
                panel.copy_buttons[group.key].click()
                self.assertEqual(self.app.clipboard().text(), panel.fields[group.key].text())
            panel.copy_all.click()
            for group in ADDRESS_GROUPS:
                self.assertIn(group.label, self.app.clipboard().text())
                self.assertIn(panel.fields[group.key].text(), self.app.clipboard().text())
            self.assertEqual(window.status.text(), '')
            self.assertTrue(window.status.isHidden())
            window.project.setCurrentIndex(window.project.findData('stock'))
            self.assertTrue(window.address_generator.isHidden())
            self.assertFalse(window.env.isHidden())
            self.assertFalse(window.table.isHidden())
            self.assertEqual(window.task.currentData(), 'register')
            self.assertIs(window.actions.itemAt(0).widget(), window.start)
            self.assertFalse(window.status.isHidden())
            window.project.setCurrentIndex(window.project.findData('exchange'))
            self.assertEqual(window.task.count(), 6)
        finally:
            window.close()
