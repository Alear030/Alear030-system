"""请假数据和权限规则。真系统里这里是数据库和现成的业务代码。

权限只在这里判断：网页接口和给模型用的工具都调同一套函数，模型看得到的不会比使用者多。
"""
from copy import deepcopy

USERS = {
    'lin': {'name': '林悦', 'role': '员工', 'manager': 'shen'},
    'zhou': {'name': '周行', 'role': '员工', 'manager': 'shen'},
    'shen': {'name': '沈言', 'role': '主管', 'manager': None},
}

RULES = """分年假、事假、病假三种。
年假和事假须在开始日期之前提交。病假可以事后补交，最晚不超过返岗后 2 个工作日。
病假超过 1 天，须在返岗后 2 个工作日内补交证明材料。
审批通过前，员工可以自行撤回；通过后要提交销假。
退回必须填写原因，5 到 100 个字。"""

SEED = [
    {'id': 1108, 'user': 'lin', 'type': '年假', 'from': '2026-12-30', 'to': '2026-12-31', 'days': 2, 'why': '家人来访', 'status': '待审批', 'reason': ''},
    {'id': 1107, 'user': 'zhou', 'type': '事假', 'from': '2026-12-25', 'to': '2026-12-25', 'days': 1, 'why': '办理证件', 'status': '待审批', 'reason': ''},
    {'id': 1105, 'user': 'zhou', 'type': '病假', 'from': '2026-12-21', 'to': '2026-12-22', 'days': 2, 'why': '发热就诊', 'status': '已通过', 'reason': ''},
    {'id': 1103, 'user': 'lin', 'type': '年假', 'from': '2026-12-18', 'to': '2026-12-18', 'days': 1, 'why': '有事', 'status': '已退回', 'reason': '事由太简单，请写清楚再提交'},
]


class Denied(Exception):
    """没有这条，或者没有权限看。两种情况说同一句话，不透露别人的单子存不存在。"""


class Store:
    def __init__(self):
        self.rows = deepcopy(SEED)

    def _show(self, row):
        return {**row, 'user': USERS[row['user']]['name']}

    def _visible(self, user, row):
        return user in USERS and user in (row['user'], USERS[row['user']]['manager'])

    def list(self, user, status=None):
        return [self._show(r) for r in self.rows if self._visible(user, r) and status in (None, r['status'])]

    def _find(self, user, rid):
        row = next((r for r in self.rows if r['id'] == rid), None)
        if not row or not self._visible(user, row):
            raise Denied(f'没有找到单号 {rid}')
        return row

    def get(self, user, rid):
        return self._show(self._find(user, rid))

    def decide(self, user, rid, ok, reason=''):
        row = self._find(user, rid)
        if USERS[row['user']]['manager'] != user or row['status'] != '待审批':
            raise Denied('这张单子现在不能由你审批')
        if not ok and not 5 <= len(reason.strip()) <= 100:
            raise ValueError('退回原因要 5 到 100 个字')
        row.update(status='已通过' if ok else '已退回', reason='' if ok else reason.strip())
        return self._show(row)
