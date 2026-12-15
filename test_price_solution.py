import unittest
from price_catalog_live import choose_tabs, GROUPS, stock_quantity, assemble

class SolutionTests(unittest.TestCase):
    def props(self):
        return [{'title': names[0], 'sheetId': i} for i,names in enumerate(GROUPS)]
    def test_allowlist(self):
        tabs=self.props()+[{'title':'Box backup 123','sheetId':100}, {'title':'Замовлення','sheetId':101}]
        self.assertEqual(len(choose_tabs(tabs)),10)
    def test_case_spacing(self):
        tabs=self.props();tabs[0]['title']='  ЯЛИНКИ   НА КРАБАХ '
        self.assertEqual(len(choose_tabs(tabs)),10)
    def test_old_titles(self):
        self.assertEqual(len(choose_tabs([{'title':n[-1],'sheetId':i} for i,n in enumerate(GROUPS)])),10)
    def test_missing_tab_blocks(self):
        with self.assertRaises(ValueError): choose_tabs(self.props()[:-1])
    def test_ambiguous_tab_blocks(self):
        with self.assertRaises(ValueError): choose_tabs(self.props()+[{'title':'Wreaths','sheetId':100}])
    def test_quantities(self):
        self.assertEqual(stock_quantity('30'),30)
        self.assertEqual(stock_quantity('0'),0)
    def test_negative_text(self):
        self.assertEqual(stock_quantity('Не наявні'),0)
    def test_positive_not_fake_quantity(self):
        self.assertIsNone(stock_quantity('Наявні'))
    def test_dates_not_quantities(self):
        self.assertIsNone(stock_quantity('Очікується 20.11'))
    def test_blank_unknown(self):
        self.assertIsNone(stock_quantity(''))
    def test_duplicate_blocks(self):
        with self.assertRaises(ValueError):
            assemble([({'title':'a','sheetId':1},[1]),({'title':'b','sheetId':2},[1])],lambda rows:[{'article':'Cr3-150'}])
    def test_empty_blocks(self):
        with self.assertRaises(ValueError): assemble([({'title':'a','sheetId':1},[])],lambda rows:[])
    def test_exact_case_distinct(self):
        m,_=assemble([({'title':'a','sheetId':1},[1])],lambda rows:[{'article':'Cr3-150'},{'article':'cr3-150'}])
        self.assertEqual(len(m),2)

    def test_pot_model_uses_detailed_bilingual_name(self):
        # The photo-link column can have a mixed-language short title.
        # The second model column has the actual Ukrainian name.
        from catalog_parser import parse_rows
        from catalog import category_of
        rows = [
            ['Name of model (Click for more photo)', 'Name of model',
             'Наявність', 'Article', 'Height, m', 'Ціна дроп 2, грн'],
            ['Grace / Грейс in pot', 'Grace іn pot / Грейс в горщику',
             'Наявні', 'Cr7p-60', '0,6', '1000'],
            ['', '', 'Наявні', 'Cr7p-80', '0,8', '1200'],
            ['', '', 'Наявні', 'Cr7p-110', '1,1', '1600'],
            ['Ukrainian in a pot', 'Ukrainian in a pot / Українська в горщику',
             'Наявні', 'Cr3p-80', '0,8', '1200'],
        ]
        items = parse_rows(rows)
        self.assertEqual([i['article'] for i in items],
                         ['Cr7p-60', 'Cr7p-80', 'Cr7p-110', 'Cr3p-80'])
        self.assertEqual([i['model_ua'] for i in items[:3]],
                         ['Грейс в горщику'] * 3)
        self.assertEqual([category_of(i) for i in items],
                         ['Ялинки в горщику'] * 4)

if __name__=='__main__':unittest.main()
