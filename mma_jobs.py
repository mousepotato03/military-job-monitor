#!/usr/bin/env python3
"""Read the public MMA job-posting API from your own authorized network.
No third-party Python packages. Set MMA_API_KEY or enter it interactively.
Saves a credential-free JSON export, plus a filtered candidate list.
"""
import argparse
import datetime as dt
import getpass
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

BASE = 'https://apis.data.go.kr/1300000/CyJeongBo'
# Official docs publish the base. Some gateway configurations expose /list.
ENDPOINTS = (BASE + '/list', BASE)
FIELDS = {
    'cygonggoNo': 'posting_id', 'eopcheNm': 'company', 'cyjemokNm': 'title',
    'ddeopmuNm': 'duties', 'eopjongGbcdNm': 'industry', 'eopjongGbcd': 'industry_code',
    'geunmujy': 'address', 'gyeongryeokGbcdNm': 'experience', 'cjhakryeok': 'education',
    'gyjogeonCdNm': 'salary', 'magamDt': 'deadline', 'sschaeyongYn': 'ongoing',
    'yeokjongBrcdNm': 'military_type', 'yowonGbcdNm': 'service_type',
    'yuhyoYn': 'valid', 'ccdatabalsaengDtm': 'created', 'cjdatabyeongyeongDtm': 'updated',
    'jeopsubb': 'application_method',
}
TECH = {'Android': r'android|안드로이드|(?:\bAOS\b)|kotlin|코틀린', 'PHP': r'\bphp\b|laravel|라라벨', 'Flutter': r'flutter|플러터|\bdart\b'}
NEAR = ('파주시', '파주', '고양시', '고양', '일산', '덕양', '마포구', '마포', '은평구', '은평', '상암', '김포시', '김포', '강서구', '서대문구')


def tag(t):
    return t.rsplit('}', 1)[-1]


def clean(s):
    return ' '.join((s or '').split())


def field(root, name):
    return next((clean(n.text) for n in root.iter() if tag(n.tag).casefold() == name.casefold()), '')


def parse_xml(payload):
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        raise RuntimeError('API 응답을 XML로 읽지 못했습니다.') from None
    code = field(root, 'resultCode') or field(root, 'returnReasonCode')
    if code and code not in ('0', '00', '0000'):
        # Never print raw body or URL (could contain the credential).
        raise RuntimeError(f'API 오류 코드: {code[:20]}')
    if field(root, 'errMsg') and not field(root, 'resultCode'):
        raise RuntimeError('API에서 오류 응답을 반환했습니다.')
    items = []
    containers = [n for n in root.iter() if tag(n.tag).casefold() == 'item']
    # Some XML responses use custom element names under <items>.
    if not containers:
        for n in root.iter():
            if tag(n.tag).casefold() == 'items':
                containers.extend(c for c in n if field(c, 'cygonggoNo'))
    for item in containers:
        item_map = {tag(c.tag).casefold(): clean(c.text) for c in item}
        row = {display: item_map.get(origin.casefold(), '') for origin, display in FIELDS.items()}
        if row['posting_id']:
            items.append(row)
    total = field(root, 'totalCount')
    try:
        total = int(total)
    except ValueError:
        total = None
    if not items and not code and total is None and not any(tag(n.tag).casefold() == 'items' for n in root.iter()):
        raise RuntimeError('예상한 채용공고 응답 구조가 아닙니다.')
    return items, total


def request(endpoint, key, page, size):
    params = urllib.parse.urlencode({'serviceKey': key, 'numOfRows': size, 'pageNo': page})
    try:
        with urllib.request.urlopen(urllib.request.Request(endpoint + '?' + params, headers={'Accept':'application/xml', 'User-Agent':'mma-job-reader/1.0'}), timeout=35) as response:
            return parse_xml(response.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f'HTTP {e.code}') from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise RuntimeError('API 연결에 실패했습니다. 네트워크 및 API 서버 상태를 확인하세요.') from None


def request_with_retry(endpoint, key, page, size):
    """Retry transient errors without losing successfully fetched pages."""
    for attempt in range(1, 4):
        try:
            return request(endpoint, key, page, size)
        except RuntimeError as exc:
            message = str(exc)
            transient = (
                message.startswith('API 연결에 실패')
                or message == 'API 응답을 XML로 읽지 못했습니다.'
                or bool(re.fullmatch(r'HTTP (408|425|429|5[0-9]{2})', message))
            )
            if not transient or attempt == 3:
                raise
            delay = 2 ** attempt
            print(f'페이지 {page} 조회 일시 오류: {message} / {delay}초 후 재시도 ({attempt}/2)', file=sys.stderr)
            time.sleep(delay)


class IncompleteCollection(RuntimeError):
    """The count or pagination changed during a scan."""


def fetch_once(key, size, max_pages, endpoint=None):
    endpoints = (endpoint,) if endpoint else ENDPOINTS
    first = None
    errors = []
    for url in endpoints:
        try:
            first = request_with_retry(url, key, 1, size)
            endpoint = url
            break
        except RuntimeError as exc:
            errors.append(str(exc))
    if first is None:
        raise RuntimeError('첫 페이지 조회 실패: ' + ' / '.join(errors))
    all_rows = {}
    page = 1
    expected = first[1]
    while True:
        rows, total = first if page == 1 else request_with_retry(endpoint, key, page, size)
        previous = len(all_rows)
        for row in rows:
            all_rows[row['posting_id']] = row
        print(f'페이지 {page}: {len(rows)}건 / 고유 누적 {len(all_rows)}건 / API 총건수 {total}', file=sys.stderr)
        if total is not None:
            if expected is None:
                expected = total
            elif total != expected:
                raise IncompleteCollection(f'수집 중 API 총건수 변경: {expected} → {total}')
        if rows and len(all_rows) == previous:
            raise IncompleteCollection('동일한 페이지가 반복되었습니다.')
        if expected is not None and len(all_rows) > expected:
            raise IncompleteCollection(f'고유 수집 건수 {len(all_rows)}가 API 총건수 {expected}를 초과했습니다.')
        if expected is not None and len(all_rows) == expected:
            break
        if not rows:
            if expected is not None and len(all_rows) < expected:
                raise IncompleteCollection(f'API 총건수 {expected}건, 고유 수집 {len(all_rows)}건: 빈 페이지가 반환되었습니다.')
            break
        if page >= max_pages:
            raise RuntimeError('최대 페이지 제한에 도달했습니다. --max-pages 값을 늘리세요.')
        page += 1
        time.sleep(0.2)
    return list(all_rows.values())


def fetch(key, size, max_pages, endpoint=None):
    """Retry an inconsistent full scan, never publish a partial union."""
    for attempt in range(1, 4):
        try:
            return fetch_once(key, size, max_pages, endpoint)
        except IncompleteCollection as exc:
            if attempt == 3:
                raise RuntimeError(f'전체 수집 3회 시도 후에도 불완전: {exc}') from None
            delay = 5 * attempt
            print(f'전체 수집 불일치: {exc} / {delay}초 후 처음부터 재수집 ({attempt}/2)', file=sys.stderr)
            time.sleep(delay)


def date_parse(value):
    for fmt in ('%Y-%m-%d', '%Y%m%d', '%d/%m/%Y', '%Y.%m.%d'):
        try:
            return dt.datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    return None


def shortlist(rows, today):
    out = []
    for row in rows:
        if row['valid'].upper() != 'Y':
            continue
        if '보충역' not in row['military_type'] or '산업기능요원' not in row['service_type']:
            continue
        deadline = date_parse(row['deadline'])
        ongoing = row['ongoing'].upper() == 'Y'
        if deadline and deadline < today and not ongoing:
            continue
        if not deadline and not ongoing:
            continue
        if not any(region in row['address'] for region in NEAR):
            continue
        desc = row['title'] + ' ' + row['duties']
        tech = [label for label, pattern in TECH.items() if re.search(pattern, desc, re.IGNORECASE)]
        if not tech and '정보처리' not in row['industry'] and not re.search(r'개발|프로그래머|software|developer|\bS/?W\b|소프트웨어|(?:\bIT\b)|정보처리|정보기술|전산|웹(?:사이트|서비스|개발|운영|관리)|앱(?:개발|운영|관리)|\bQA\b|품질\s*보증|테스트|검증\s*자동화|테스트\s*자동화|기술\s*지원|시스템\s*(?:운영|관리|유지보수|엔지니어)|서비스\s*(?:운영|관리)|서버|인프라|네트워크|클라우드|보안|데이터\s*(?:분석|엔지니어|처리)|(?:AI|인공지능)\s*(?:개발|분석|엔지니어)|쇼핑몰\s*(?:개발|유지관리|유지보수)|자사몰\s*(?:개발|유지관리|유지보수)', desc, re.IGNORECASE):
            continue
        out.append({**row, 'matched_tech': tech, 'review_status': '기술 명시 후보' if tech else 'IT 관련 후보 (기술 상세 확인 필요)', 'verify': ['보충역 신규편입 가능 여부', '공고 상세 기술 요건', '운정 기준 평일 출근 소요시간']})
    return sorted(out, key=lambda r: (-len(r['matched_tech']), r['deadline'], r['company']))


def write_json(path, data):
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)


def self_test():
    raw = b'''<response><header><resultCode>00</resultCode></header><body><items><item><cygonggoNo>123</cygonggoNo><eopcheNm>Sample</eopcheNm><cyjemokNm>PHP Flutter developer</cyjemokNm><geunmujy>\xec\x84\x9c\xec\x9a\xb8 \xeb\xa7\x88\xed\x8f\xac\xea\xb5\xac</geunmujy><yeokjongBrcdNm>\xeb\xb3\xb4\xec\xb6\xa9\xec\x97\xad</yeokjongBrcdNm><yowonGbcdNm>\xec\x82\xb0\xec\x97\x85\xea\xb8\xb0\xeb\x8a\xa5\xec\x9a\x94\xec\x9b\x90</yowonGbcdNm><yuhyoYn>Y</yuhyoYn><magamDt>31/12/2099</magamDt></item></items><totalCount>1</totalCount></body></response>'''
    rows, total = parse_xml(raw)
    assert total == 1 and len(rows) == 1
    result = shortlist(rows, dt.date(2026, 11, 28))
    assert len(result) == 1 and result[0]['matched_tech'] == ['PHP', 'Flutter']
    assert not shortlist([{**rows[0], 'valid':'N'}], dt.date(2026, 11, 28))
    assert not shortlist([{**rows[0], 'military_type':'현역'}], dt.date(2026, 11, 28))
    assert not shortlist([{**rows[0], 'address':'서울 강남구'}], dt.date(2026, 11, 28))
    # Retain nearby IT work even without the preferred technology keywords.
    qa = {**rows[0], 'title':'소프트웨어 QA 엔지니어', 'duties':'테스트 자동화 및 고객지원', 'industry':'기타'}
    assert shortlist([qa], dt.date(2026, 11, 28))[0]['matched_tech'] == []
    ops = {**rows[0], 'title':'전산 및 시스템 운영', 'duties':'서비스 유지보수', 'industry':'기타'}
    assert len(shortlist([ops], dt.date(2026, 11, 28))) == 1
    non_it = {**rows[0], 'title':'단순 생산직', 'duties':'포장 및 조립', 'industry':'제조업'}
    assert not shortlist([non_it], dt.date(2026, 11, 28))
    # Simulate temporary page failures and count drift without live credentials.
    from unittest.mock import patch
    a, b, c = ({'posting_id': str(i)} for i in range(1, 4))
    endpoint = ENDPOINTS[0]
    with patch(__name__ + '.time.sleep'):
        with patch(__name__ + '.request', side_effect=[([a, b], 3), RuntimeError('API 연결에 실패했습니다.'), ([c], 3)]) as req:
            assert fetch('test', 2, 10, endpoint) == [a, b, c]
            assert [call.args[2] for call in req.call_args_list] == [1, 2, 2]
        with patch(__name__ + '.request', side_effect=[([a, b], 3), ([], 3), ([a, b], 2)]) as req:
            assert fetch('test', 2, 10, endpoint) == [a, b]
            assert [call.args[2] for call in req.call_args_list] == [1, 2, 1]
        with patch(__name__ + '.request', side_effect=[([a, b], 3), ([c], 4), ([a, b], 2)]):
            assert fetch('test', 2, 10, endpoint) == [a, b]
        with patch(__name__ + '.request', side_effect=[([a, b], 3), ([], 3)] * 3):
            try:
                fetch('test', 2, 10, endpoint)
            except RuntimeError as exc:
                assert '3회 시도' in str(exc)
            else:
                raise AssertionError('불완전 수집을 정상 결과로 반환했습니다.')
        with patch(__name__ + '.request', side_effect=[RuntimeError('HTTP 403')]) as req:
            try:
                fetch('test', 2, 10, endpoint)
            except RuntimeError:
                assert req.call_count == 1
            else:
                raise AssertionError('인증 오류를 정상으로 처리했습니다.')
        with patch(__name__ + '.request', return_value=([], 0)):
            assert fetch('test', 2, 10, endpoint) == []
    print('XML 파싱·필터·수집 재시도 자체 테스트 통과')


def main():
    p = argparse.ArgumentParser(description='병역일터 채용공고 수집 및 운정 인근 개발 후보 필터')
    p.add_argument('--out', type=Path, default=Path('mma_output'))
    p.add_argument('--page-size', type=int, default=100)
    p.add_argument('--max-pages', type=int, default=1500)
    p.add_argument('--endpoint', help='공식 참고문서에 명시된 정확한 API 호출 주소가 다른 경우 지정')
    p.add_argument('--self-test', action='store_true')
    args = p.parse_args()
    if args.self_test:
        self_test(); return 0
    if not 1 <= args.page_size <= 1000 or args.max_pages < 1:
        p.error('page-size는 1~1000, max-pages는 1 이상이어야 합니다.')
    if args.endpoint:
        parsed = urllib.parse.urlsplit(args.endpoint)
        if parsed.scheme != 'https' or parsed.hostname != 'apis.data.go.kr' or parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.query or parsed.fragment:
            p.error('공식 apis.data.go.kr HTTPS 주소만 사용할 수 있습니다.')
    key = os.environ.get('MMA_API_KEY', '').strip() or getpass.getpass('병역일터 일반 인증키: ').strip()
    if not key:
        print('인증키 미입력', file=sys.stderr); return 2
    try:
        rows = fetch(key, args.page_size, args.max_pages, args.endpoint)
        now = dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
        candidates = shortlist(rows, now.date())
        args.out.mkdir(parents=True, exist_ok=True)
        metadata = {'collected_at_kst': now.isoformat(), 'total_postings': len(rows), 'candidate_count': len(candidates)}
        write_json(args.out/'all_jobs.json', {**metadata, 'jobs': rows})
        write_json(args.out/'candidates.json', {**metadata, 'jobs': candidates})
        print(f'전체 {len(rows)}건, 검토 후보 {len(candidates)}건. 결과: {args.out}/candidates.json')
        for row in candidates:
            print(f"- {row['company']} | {row['title']} | {row['address']} | {', '.join(row['matched_tech']) or '기술 미확인'} | {row['deadline']}")
        return 0
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr); return 1


if __name__ == '__main__':
    raise SystemExit(main())
