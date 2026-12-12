"""공개 기능 설정의 Nex 참조를 중앙 금액 파일에서 해석한다."""

import copy
import json
from decimal import Decimal,InvalidOperation
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
NEX_PATH=ROOT/'config/nex.json'


def load_nex(path=None):
    """토큰을 사용하지 않고 중앙 금액 설정을 읽고 객체 형식을 검사한다."""
    target=Path(path) if path is not None else NEX_PATH
    value=json.loads(target.read_text(encoding='utf-8-sig'))
    if not isinstance(value,dict):raise ValueError('config/nex.json은 JSON 객체여야 합니다.')
    def validate(item,key):
        """중앙 파일의 모든 금액을 사용 전에 검사하여 잘못된 설정의 부분 적용을 막는다."""
        if isinstance(item,dict):
            for name,child in item.items():validate(child,f'{key}.{name}')
            return
        try:amount=Decimal(str(item))
        except InvalidOperation:raise ValueError(f'Nex 설정 {key}는 숫자여야 합니다.') from None
        if isinstance(item,bool) or not amount.is_finite() or not 0<=amount<=10**12:raise ValueError(f'Nex 설정 {key}의 금액 범위를 확인하세요.')
    validate(value,'nex')
    return value


def nex_value(key,default=None,*,integer=True):
    """점으로 구분한 중앙 설정값을 조회하고 유효한 음이 아닌 금액만 허용한다."""
    value=load_nex()
    for part in key.split('.'):
        if not isinstance(value,dict) or part not in value:
            if default is not None:return default
            raise ValueError(f'config/nex.json에 {key} 설정이 없습니다.')
        value=value[part]
    try:amount=Decimal(str(value))
    except InvalidOperation:raise ValueError(f'Nex 설정 {key}는 숫자여야 합니다.') from None
    if isinstance(value,bool) or not amount.is_finite() or not 0<=amount<=10**12 or (integer and type(value) is not int):
        raise ValueError(f'Nex 설정 {key}의 금액 범위를 확인하세요.')
    return value


def resolve_config(value,money=None):
    """중첩 객체와 배열의 $nex 참조만 해석하고 원본과 저장된 스냅샷은 바꾸지 않는다."""
    if money is None and isinstance(value,(dict,list)) and '"$nex"' in json.dumps(value):money=load_nex()
    if isinstance(value,dict):
        if '$nex' in value:
            if set(value)!={'$nex'} or not isinstance(value['$nex'],str):raise ValueError('$nex 참조에는 설정 경로 하나만 입력하세요.')
            current=load_nex() if money is None else money
            for part in value['$nex'].split('.'):
                if not isinstance(current,dict) or part not in current:raise ValueError(f"Nex 설정 참조를 찾을 수 없습니다: {value['$nex']}")
                current=current[part]
            if isinstance(current,(dict,list,bool)) or current is None:raise ValueError('Nex 참조 대상은 숫자여야 합니다.')
            try:amount=Decimal(str(current))
            except InvalidOperation:raise ValueError('Nex 참조 대상은 숫자여야 합니다.') from None
            if not amount.is_finite() or not 0<=amount<=10**12:raise ValueError('Nex 참조 금액 범위를 확인하세요.')
            return copy.deepcopy(current)
        return {key:resolve_config(item,money) for key,item in value.items()}
    if isinstance(value,list):return [resolve_config(item,money) for item in value]
    return value


def read_config(path):
    """공개 JSON 파일의 중앙 금액 참조를 같은 읽기 스냅샷으로 해석한다."""
    value=json.loads(Path(path).read_text(encoding='utf-8-sig'))
    # 참조가 없는 시험용 설정은 중앙 파일에 의존하지 않는다.
    if '"$nex"' not in json.dumps(value):return value
    return resolve_config(value,load_nex())


def automatic_fine(plan):
    """도배 횟수 또는 금지어 규칙별 설정 중 최대 한 건의 벌금만 선택한다."""
    if plan.get('delete_only') or plan.get('kind') in ('review','invalid') or plan.get('fine_eligible') is False:return 0
    if 'spam_count' in plan:
        return nex_value(f"automatic_fines.spam.{min(5,max(1,plan['spam_count']))}",0)
    amounts=[nex_value('automatic_fines.banned_words.default',0)]
    for ident in plan.get('fine_rule_ids',[]):amounts.append(nex_value(f'automatic_fines.banned_words.by_rule.{ident}',0))
    return max(amounts)
