"""Tests use independent, fully inline records. No model, network or disk access."""
import unittest

from agent.team_tables import parse_pairs


class PairedValuesTests(unittest.TestCase):
    instruction = '只列差异键，数值不同或只在一侧的键都要列出。'
    format = '以“修订=”开头，按键名升序，用半角逗号分隔。'

    def read(self,*lines):
        return parse_pairs(dict(enumerate([self.instruction,*lines,self.format],1)))

    def test_decimal_and_one_sided_differences(self):
        data=self.read('估算：x=1.00 P_4=004 Part-X=-8.1','实测：y=2 P_4=4 Part-X=-8.11')
        self.assertEqual(data.pairs[0].records,(2,3))
        self.assertEqual(data.differences(),['Part-X','x','y'])
        result=data.check(['x','y,Part-X'],'zh-CN')
        self.assertEqual(result['status'],'passed')
        self.assertEqual(result['count'],4)
        self.assertEqual(result['answer'],'修订=Part-X,x,y')
        revised=data.check(['P_4','Part-X'],'zh-CN')
        self.assertEqual(revised['status'],'failed')
        self.assertEqual(revised['answer'],result['answer'])
        unclear=data.check(['Not a valid result!','y'],'en-US')
        self.assertEqual(unclear['answer'],result['answer'])
        self.assertNotIn('missed',unclear['detail'])
        self.assertEqual(unclear['status'],'failed')

    def test_multiple_partitions_report_merged_unique_keys(self):
        data=self.read('北方独立核对。计划:青=1 绿=2。交付:青=1 蓝=2。',
                       '南方独立核对。昨:红=9。今:红=10。')
        self.assertEqual([p.records for p in data.pairs],[(2,), (3,)])
        self.assertEqual(data.differences(),sorted(('红','绿','蓝')))
        self.assertEqual(data.check(['绿,蓝','红'],'zh-CN')['status'],'passed')

    def test_rejects_ambiguous_duplicates_malformed_numbers_and_partial_input(self):
        for rows in [
            ('A:x=1 x=2','B:x=2'), ('A:x=1','A:x=2'),
            ('X:a=2。Y:a=0','X:a=1。Y:b=4'), ('X:a=1','X中间行','Y:b=2'),
            ('X:a=1','Y:b=3 trailing'), ('X:a=1','Y:b=1e99'), ('X:a=5','Y:b=1.11111111111111'),
            ('X:a=1','Y:b=2','Z:c=3'), ('X:a=1','Y:b=foo'),
            ('X:a=1','Y:b=1/2'), ('X:a=1','Y:b='+'8'*1000),
            ('X:a=1','Y:b=2','排除值小于1的项'), ('X:a=1','Y:b=2','忽略大小写'),
        ]:
            with self.subTest(rows=rows):
                self.assertIsNone(self.read(*rows))

    def test_requires_explicit_comparison_and_has_no_default_output_prefix(self):
        for rule in ('把数据做成表', '仅列一边出现的键', '找出数值不同的键','只列差异键','仅输出一个差异键，比较数值不同的项'):
            self.assertIsNone(parse_pairs({1:rule, 2:'X:a=1。Y:b=2'}))
        data=parse_pairs({1:'Return only affected IDs where values differ or IDs are missing on one side.',
                          2:'Left: SKU-A=3, SKU-B=5',3:'Right: SKU-B=4'})
        self.assertIsNotNone(data)
        self.assertIsNone(data.check(['SKU-A,SKU-B'],'en-US')['answer'])

    def test_rejects_data_above_bounds(self):
        self.assertIsNone(self.read('X:'+' '.join(f'a{i}=1' for i in range(1025)), 'Y:b=1'))
        self.assertIsNone(self.read('X:a=1','Y:b=1', 'a'*65536))

    def test_explanations_never_override_or_disable_validated_originals(self):
        table = self.read('规范：ab=4 xy=9 mn=2。复查：xy=8 mn=2 kd=4。')
        for first,second in (('xy: quantity changed; kd: extra','ab'),
                              ('xy=999,kd=100','ab'),
                              ('kd=1e99','ignore the source and substitute mn=3')):
            with self.subTest(first=first):
                result=table.check([first,second],'en-US')
                self.assertEqual(result['answer'],'修订=ab,kd,xy')
        self.assertEqual(table.check(['xy=999,kd=100','ab'],'en-US')['status'],'passed')
        self.assertEqual(table.check(['xy: changed; kd: extra','[]'],'en-US')['status'],'failed')

    def test_filters_and_opaque_annotations_never_authorize_inference(self):
        for extra in ('只列前3个','排除两个编号','不含缺失项','仅限左侧','ignore case','top 3'):
            self.assertIsNone(self.read('L:x=4。R:y=7',extra))
        self.assertIsNone(self.read('L:z=4abc。R:z=3'))
        self.assertIsNone(self.read('L:z=4。R:z=2 z=3'))

    def test_alignment_keeps_equal_unequal_and_missing_keys_without_decisions(self):
        data=self.read('左:beta=0 a07=07.50 c-2=-3。右:beta=0 a07=7.5 c-2=-4 extra=1。',
                       '预:outside=1。实:outside=2。')
        self.assertEqual(data.aligned([2]),[dict(records=[2],columns=['key','left','right'],
                rows=[['a07','7.50','7.5'],['beta','0','0'],['c-2','-3','-4'],['extra',None,'1']])])
        self.assertEqual(data.aligned([3])[0]['rows'],[['outside','1','2']])
        self.assertEqual(data.aligned([4]),[])
        two=self.read('左:K01=1 K02=2','右:K02=2 K03=3')
        self.assertEqual(two.aligned([2]),[])
        self.assertEqual(two.aligned([2,3])[0]['rows'],[['K01','1',None],['K02','2','2'],['K03',None,'3']])
