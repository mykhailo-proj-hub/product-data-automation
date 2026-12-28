"""Canonical body-free RobotsResult data; matching stays in the existing engine."""
from copy import deepcopy

from ..robots import RobotsPolicy, RobotsResult, RobotsRule, _normalize, _specificity, robots_response

FORMAT = 'M02_COMPACT_ROBOTS_RESULT_V1'


def encode(result, *, crawl_delay=None, sitemaps=()):
    policy = result.policy
    return {'format': FORMAT, 'state': result.state, 'reason': result.reason,
        'policy': None if policy is None else {'userAgent': policy.user_agent,
            'rules': [{'pattern': rule.pattern, 'allow': rule.allow, 'specificity': rule.specificity} for rule in policy.rules],
            'parsedBytes': policy.parsed_bytes, 'truncated': policy.truncated, 'decodingLosses': policy.decoding_losses},
        'crawlDelayMilliseconds': crawl_delay, 'sitemaps': list(sitemaps)}


def decode(value, user_agent):
    if (not isinstance(value, dict) or set(value) != {'format', 'state', 'reason', 'policy', 'crawlDelayMilliseconds', 'sitemaps'}
            or value['format'] != FORMAT or not isinstance(user_agent, str)
            or not 1 <= len(user_agent) <= 128
            or value['crawlDelayMilliseconds'] is not None and (type(value['crawlDelayMilliseconds']) is not int
                or not 0 <= value['crawlDelayMilliseconds'] <= 86400000)
            or not isinstance(value['sitemaps'], list) or any(not isinstance(item, str) or len(item) > 16384 for item in value['sitemaps'])):
        raise ValueError('Invalid compact robots result')
    state, reason, data = value['state'], value['reason'], value['policy']
    allowed = {('NO_RULES', 'ROBOTS_NOT_PRESENT'), ('RULES', 'ROBOTS_PARSED'),
        ('DENY', 'ROBOTS_ACCESS_DENIED'), ('UNAVAILABLE', 'ROBOTS_UNAVAILABLE'), ('UNAVAILABLE', 'ROBOTS_PARSE_LIMIT')}
    if (state, reason) not in allowed:
        raise ValueError('Unsupported compact robots result')
    policy = None
    if data is not None:
        if (not isinstance(data, dict) or set(data) != {'userAgent', 'rules', 'parsedBytes', 'truncated', 'decodingLosses'}
                or data['userAgent'] != user_agent or not isinstance(data['rules'], list)
                or type(data['parsedBytes']) is not int or not 0 <= data['parsedBytes'] <= 500 * 1024
                or type(data['truncated']) is not bool or type(data['decodingLosses']) is not bool):
            raise ValueError('Invalid compact robots policy')
        rules = []
        for rule in data['rules']:
            if (not isinstance(rule, dict) or set(rule) != {'pattern', 'allow', 'specificity'}
                    or not isinstance(rule['pattern'], str) or not rule['pattern'].startswith(('/', '*'))
                    or _normalize(rule['pattern'], pattern=True) != rule['pattern']
                    or type(rule['allow']) is not bool or type(rule['specificity']) is not int
                    or rule['specificity'] != _specificity(rule['pattern'])):
                raise ValueError('Invalid compact robots rule')
            rules.append(RobotsRule(rule['pattern'], rule['allow'], rule['specificity']))
        if len(set(rules)) != len(rules):
            raise ValueError('Duplicate compact robots rule')
        policy = RobotsPolicy(user_agent, tuple(rules), data['parsedBytes'], data['truncated'], data['decodingLosses'])
    if (state == 'RULES' and (policy is None or policy.truncated)
            or state in {'NO_RULES', 'DENY'} and policy is not None
            or state == 'UNAVAILABLE' and ((reason == 'ROBOTS_PARSE_LIMIT') != bool(policy and policy.truncated))):
        raise ValueError('Compact robots state/policy mismatch')
    return RobotsResult(state, policy, reason)


def compact_passport(passport):
    """Installation-only conversion of an independently rebuilt raw passport."""
    import base64
    result = deepcopy(passport)
    robots = result['robots']; response = robots['response']
    derived = robots_response(response['status'], base64.b64decode(response['bodyBase64'], validate=True),
        result['userAgent'], complete=response['complete'])
    result['robots'] = encode(derived, crawl_delay=robots['crawlDelayMilliseconds'], sitemaps=robots['sitemaps'])
    return result
