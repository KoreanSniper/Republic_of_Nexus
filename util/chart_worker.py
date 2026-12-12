"""잔액 목록만 표준 입력으로 받아 PNG를 반환하는 독립 그래프 작업자다."""

import json
import sys


def main():
    """봇·DB·토큰을 초기화하지 않고 지정된 그래프 하나만 생성한다."""
    kind = sys.argv[1]
    points = json.loads(sys.stdin.buffer.read(1024 * 1024))
    if kind == 'shop':
        from util.shop_chart import render_shop_chart as render
    elif kind == 'stock':
        from util.stock_chart import render_stock_chart as render
    else:
        raise ValueError('지원하지 않는 그래프 종류입니다.')
    image = render(points)
    try:
        sys.stdout.buffer.write(image.getvalue())
    finally:
        image.close()


if __name__ == '__main__':
    main()
