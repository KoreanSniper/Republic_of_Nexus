"""광고 원문과 파일 설명용 주석을 구분한다."""


def advertisement_lines(folder):
    """텍스트 파일에서 빈 줄·주석·중복을 제외한 실제 광고 문구만 순서대로 읽는다."""
    lines=[]
    seen=set()
    for path in sorted(folder.glob('*.txt')):
        for raw in path.read_text(encoding='utf-8-sig').splitlines():
            line=raw.strip()
            if not line or line.startswith('#') or line in seen:
                continue
            seen.add(line)
            lines.append(line)
    return lines
