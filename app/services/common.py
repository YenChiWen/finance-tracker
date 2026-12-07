"""商業邏輯層共用的東西。"""

from decimal import ROUND_HALF_UP, Decimal


class ServiceError(ValueError):
    """使用者輸入不合法時拋出，訊息會直接顯示在畫面上。"""


_FULLWIDTH = str.maketrans("０１２３４５６７８９＋－×÷＊／（）．，", "0123456789+-*/*/().,")


def eval_amount(text: str, max_len: int = 100) -> Decimal:
    """計算金額算式，例如「200+121」「3*45」「(120+80)/2」。只允許數字和 + − × ÷ 與括號。"""
    import ast

    text = text.translate(_FULLWIDTH).replace(",", "").replace("x", "*").replace("X", "*").replace("−", "-").strip()
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise ServiceError("金額必須是整數或算式，例如 200+121") from exc

    def ev(node) -> Decimal:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return Decimal(str(node.value))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            v = ev(node.operand)
            return v if isinstance(node.op, ast.UAdd) else -v
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            a, b = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Add):
                return a + b
            if isinstance(node.op, ast.Sub):
                return a - b
            if isinstance(node.op, ast.Mult):
                return a * b
            if b == 0:
                raise ServiceError("不能除以 0")
            return a / b
        raise ServiceError("金額必須是整數或算式，只能用數字和 + − × ÷")

    if len(text) > max_len:
        raise ServiceError("算式太長了")
    return ev(tree)


def parse_amount(value: str | int) -> int:
    """把使用者輸入的金額轉成正整數（允許千分位逗號，也可以輸入算式，例如 200+121）。"""
    if isinstance(value, int):
        amount = value
    else:
        text = str(value).strip().replace(",", "")
        if not text:
            raise ServiceError("請輸入金額")
        if text.isdigit():
            amount = int(text)
        else:
            amount = int(eval_amount(text).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if amount <= 0:
        raise ServiceError("金額必須大於 0")
    return amount


def eval_sum(expr: str) -> int:
    """本金這類可以一路加下去的算式（例如 100000+5000-20000），四捨五入成整數。"""
    return int(eval_amount(str(expr).strip().lstrip("="), max_len=2000).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
