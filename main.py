import csv
import os
import shutil
import logging
import requests
import zipfile
import json
import ipaddress
from collections import defaultdict


def sort_ip_cidr(ip_cidr):
    """去重、聚合（合并相邻/重叠网段）并按网络地址数值排序。

    IPv4 在前，IPv6 在后；覆盖范围与原始列表完全等价，仅压缩为最小 CIDR 集合。
    无法解析的条目按字符串排序追加在后。
    """
    v4 = []
    v6 = []
    invalid = []
    for cidr in set(ip_cidr):
        try:
            net = ipaddress.ip_network(cidr, strict=False)
            (v4 if net.version == 4 else v6).append(net)
        except ValueError:
            invalid.append(cidr)
    collapsed = list(ipaddress.collapse_addresses(v4)) + list(ipaddress.collapse_addresses(v6))
    collapsed.sort(key=lambda n: (n.version, int(n.network_address), n.prefixlen))
    return [str(n) for n in collapsed] + sorted(invalid)


def sort_unique(values):
    # 去重并按字符串排序
    return sorted(set(values))


# ─────────────────────────── 排除名单 ───────────────────────────
# 规则集每天从上游 blackmatrix7 重新生成, 想去掉的条目写在这里 (手改 rule/ 下的结果第二天就被覆盖).
# 键 = 规则集名 (rule/ 下的目录名), 值 = {字段: [条目, ...]}, 字段名跟 sing-box 规则集一致:
#   domain          删掉这个完整域名
#   domain_suffix   删掉这个后缀, 连同它下面的子域名 (domain / domain_suffix 里以 ".后缀" 结尾的条目)
#   domain_keyword  删掉这个关键字, 连同包含它的 domain / domain_suffix (不然 stripe.com 这类条目照样匹配)
#   ip_cidr         从网段里扣掉这段地址 (大网段会被拆开, 只去掉重叠部分)
#   process_name    删掉这个进程名 / 安卓包名
# 生成时日志会列出删掉了什么; 删完还会被别的条目匹配到 (比如更短的后缀、别的关键字) 会告警.
CN_EXCLUDE = {
    # Stripe 是美国的支付服务, 交给 ai-proxy-rules 的 ai-payment 走代理, 付款地区跟账户一致
    'domain_keyword': ['stripe'],
    # TikTok 国际版, 国内不能直连
    'domain_suffix': ['tiktokrow-cdn.com', 'tiktoknewaccount.com'],
    'process_name': ['com.zhiliaoapp.musically'],
}
EXCLUDE = {
    'ChinaMax': CN_EXCLUDE,
    'ChinaMaxNoIP': CN_EXCLUDE,
}
EXCLUDE_FIELDS = ('domain', 'domain_suffix', 'domain_keyword', 'ip_cidr', 'process_name')
# 实际用到的排除项, 用来发现写错的规则集名
applied_excludes = set()


def check_exclude_config():
    for entry, rules in EXCLUDE.items():
        unknown = set(rules) - set(EXCLUDE_FIELDS)
        if unknown:
            logging.critical(f'EXCLUDE[{entry!r}] has unknown fields: {sorted(unknown)}')
            exit(1)
        for cidr in rules.get('ip_cidr', []):
            try:
                ipaddress.ip_network(cidr, strict=False)
            except ValueError:
                logging.critical(f'EXCLUDE[{entry!r}] has invalid ip_cidr: {cidr}')
                exit(1)


def _under_suffix(value, suffix):
    # value 是否等于 suffix 或是它的子域名 (条目可能带前导点)
    value = value.lstrip('.')
    return value == suffix or value.endswith('.' + suffix)


def _matched_by(domain, fields):
    # 按 sing-box 的匹配方式, domain 会被剩下的哪个条目匹配到
    if domain in fields['domain']:
        return f'domain {domain}'
    for suffix in fields['domain_suffix']:
        if suffix.startswith('.'):
            if domain.endswith(suffix):
                return f'domain_suffix {suffix}'
        elif domain == suffix or domain.endswith('.' + suffix):
            return f'domain_suffix {suffix}'
    for keyword in fields['domain_keyword']:
        if keyword in domain:
            return f'domain_keyword {keyword}'
    return None


def _subtract_cidrs(cidrs, removes):
    nets = []
    kept_invalid = []
    for cidr in cidrs:
        try:
            nets.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            kept_invalid.append(cidr)
    removed = []
    for remove in removes:
        remove_net = ipaddress.ip_network(remove, strict=False)
        result = []
        for net in nets:
            if net.version != remove_net.version or not net.overlaps(remove_net):
                result.append(net)
            elif net.subnet_of(remove_net):
                removed.append(str(net))
            else:
                # 两个 CIDR 重叠只可能是包含关系, 这里 remove_net 在 net 里面
                removed.append(f'{remove_net} (from {net})')
                result.extend(net.address_exclude(remove_net))
        nets = result
    return [str(n) for n in nets] + kept_invalid, removed


def apply_exclude(entry, fields):
    """按 EXCLUDE[entry] 从 fields (字段名 -> 列表) 里删条目, 原地修改."""
    rules = EXCLUDE.get(entry)
    if not rules:
        return
    applied_excludes.add(entry)

    def drop(field, predicate, reason):
        before = fields[field]
        fields[field] = [v for v in before if not predicate(v)]
        gone = sorted(set(before) - set(fields[field]))
        if gone:
            logging.info(f'{entry}: exclude {reason}: removed {field} {gone}')
        return len(gone)

    for keyword in rules.get('domain_keyword', []):
        n = drop('domain_keyword', lambda v: v == keyword, f'domain_keyword {keyword}')
        n += drop('domain', lambda v: keyword in v, f'domain_keyword {keyword}')
        n += drop('domain_suffix', lambda v: keyword in v, f'domain_keyword {keyword}')
        if n == 0:
            logging.info(f'{entry}: exclude domain_keyword {keyword}: not present')
    for suffix in rules.get('domain_suffix', []):
        suffix = suffix.lstrip('.')
        n = drop('domain_suffix', lambda v: _under_suffix(v, suffix), f'domain_suffix {suffix}')
        n += drop('domain', lambda v: _under_suffix(v, suffix), f'domain_suffix {suffix}')
        if n == 0:
            logging.info(f'{entry}: exclude domain_suffix {suffix}: not present')
    for domain in rules.get('domain', []):
        if drop('domain', lambda v: v == domain, f'domain {domain}') == 0:
            logging.info(f'{entry}: exclude domain {domain}: not present')
    for name in rules.get('process_name', []):
        if drop('process_name', lambda v: v == name, f'process_name {name}') == 0:
            logging.info(f'{entry}: exclude process_name {name}: not present')
    if rules.get('ip_cidr'):
        fields['ip_cidr'], removed = _subtract_cidrs(fields['ip_cidr'], rules['ip_cidr'])
        if removed:
            logging.info(f'{entry}: exclude ip_cidr {rules["ip_cidr"]}: removed {removed}')
        else:
            logging.info(f'{entry}: exclude ip_cidr {rules["ip_cidr"]}: not present')

    # 删完还会不会被别的条目匹配到
    probes = list(rules.get('domain', []))
    for suffix in rules.get('domain_suffix', []):
        suffix = suffix.lstrip('.')
        probes += [suffix, 'x.' + suffix]
    for probe in probes:
        hit = _matched_by(probe, fields)
        if hit:
            logging.warning(f'{entry}: {probe} is still matched by {hit} after exclusion')

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

headers = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/58.0.3029.110 Safari/537.3'
}

current_dir = os.getcwd()
# README 里的下载地址用哪个仓库; GitHub Actions 里自动是当前仓库
repo = os.environ.get('GITHUB_REPOSITORY', 'senshinya/singbox_ruleset')
asn_url = 'https://download.maxmind.com/app/geoip_download?edition_id=GeoLite2-ASN-CSV&license_key={}&suffix=zip'
asn_v4 = defaultdict(list)
asn_v6 = defaultdict(list)

def init():
    # 删除已有文件夹
    dir_path = os.path.join(current_dir, 'rule')
    if os.path.exists(dir_path) and os.path.isdir(dir_path):
        logging.warning(f'{dir_path} exists, delete!')
        shutil.rmtree(dir_path)
    os.makedirs(dir_path)

    # 获取 asn 文件
    maxmind_key = os.environ.get('MAXMIND_KEY', '')
    if not maxmind_key.strip():
        logging.critical('MAXMIND_KEY not set!')
        exit(1)
    logging.info('downloading asn file...')
    zip_path = os.path.join(current_dir, 'asn.zip')
    response = requests.get(asn_url.format(maxmind_key), headers=headers)
    if response.status_code == 200:
        with open(zip_path, 'wb') as file:
            file.write(response.content)
        logging.info('downloading asn file complete')
    else:
        logging.critical(f'downloading asn file error, error code {response.status_code}')
        exit(1)

    # 解压 asn 文件
    asn_folder_path = os.path.join(current_dir, 'asn')
    os.makedirs(asn_folder_path, exist_ok=True)
    with zipfile.ZipFile(zip_path, 'r') as zip_ref:
        file_list = zip_ref.namelist()
        # 检查 ZIP 文件中是否只有一个文件夹
        outer_folder = file_list[0].split('/')[0]
        for file_name in file_list:
            # 跳过第一层级的文件夹名
            if file_name.startswith(outer_folder + '/'):
                # 去掉第一层级的文件夹名
                file_name_without_outer = file_name[len(outer_folder) + 1:]
                # 设定解压的目标路径
                target_file_path = os.path.join(asn_folder_path, file_name_without_outer)
                # 解压文件到目标路径
                with open(target_file_path, 'wb') as output_file:
                    output_file.write(zip_ref.read(file_name))
        logging.info(f"unzip asn files to {asn_folder_path}")
    
    # 汇总 asn 信息
    asn_v4_file = os.path.join(asn_folder_path, 'GeoLite2-ASN-Blocks-IPv4.csv')
    asn_v6_file = os.path.join(asn_folder_path, 'GeoLite2-ASN-Blocks-IPv6.csv')
    with open(asn_v4_file, mode='r', encoding='utf-8') as f:
        csv_reader = csv.reader(f, delimiter=',')
        next(csv_reader)
        for row in csv_reader:
            if not row or len(row) < 2:
                continue
            asn_v4[int(row[1])].append(row[0])
    with open(asn_v6_file, mode='r', encoding='utf-8') as f:
        csv_reader = csv.reader(f, delimiter=',')
        next(csv_reader)
        for row in csv_reader:
            if not row or len(row) < 2:
                continue
            asn_v6[int(row[1])].append(row[0])
    logging.info('aggregating asn info finishes')

source_repo_url = "https://github.com/blackmatrix7/ios_rule_script/archive/refs/heads/master.zip"
def download_source_repo():
    logging.info('downloading rule source file...')
    source_zip = os.path.join(current_dir, 'ios_rule_script.zip')
    response = requests.get(source_repo_url, headers=headers)
    if response.status_code == 200:
        with open(source_zip, 'wb') as file:
            file.write(response.content)
        logging.info('downloading rule source complete')
    else:
        logging.critical(f'downloading rule source error, error code {response.status_code}')
        exit(1)
    source_folder = os.path.join(current_dir, 'ios_rule_script')
    os.makedirs(source_folder, exist_ok=True)
    with zipfile.ZipFile(source_zip, 'r') as zip_ref:
        zip_ref.extractall(source_folder)
        logging.info(f"unzip rule source to {source_folder}")

class RuleSet(object):
    def __init__(self, domain, domain_keyword, domain_suffix, ip_cidr, process_name):
        self.version = 2
        self.rules = list()
        if len(domain) != 0 or len(domain_keyword) != 0 or len(domain_suffix) != 0 or len(ip_cidr) != 0:
            rule = dict()
            if len(domain) != 0:
                rule['domain'] = sort_unique(domain)
            if len(domain_keyword) != 0:
                rule['domain_keyword'] = sort_unique(domain_keyword)
            if len(domain_suffix) != 0:
                rule['domain_suffix'] = sort_unique(domain_suffix)
            if len(ip_cidr) != 0:
                rule['ip_cidr'] = sort_ip_cidr(ip_cidr)
            self.rules.append(rule)
        if len(process_name) != 0:
            rule = dict()
            rule['process_name'] = sort_unique(process_name)
            self.rules.append(rule)

subs = ["Assassin'sCreed", "Cloud"]
def translate_rule():
    source_folder = os.path.join(current_dir, 'ios_rule_script/ios_rule_script-master/rule/Clash')
    target_folder = os.path.join(current_dir, 'rule')
    for entry in os.listdir(source_folder):
        if entry == 'CGB':
            continue
        source_dir = os.path.join(source_folder, entry)
        target_dir = os.path.join(target_folder, entry)
        if not os.path.isdir(os.path.join(source_folder, entry)):
            continue
        if entry in subs:
            for subEntry in os.listdir(source_dir):
                sub_source_dir = os.path.join(source_dir, subEntry)
                sub_target_dir = os.path.join(target_folder, subEntry)
                translate_source_to_target(subEntry, sub_source_dir, sub_target_dir)
        else:
            translate_source_to_target(entry, source_dir, target_dir)

    logging.info(f"finish translating clash rules")

def translate_source_to_target(entry, source_dir, target_dir):
    if not os.path.exists(target_dir):
        os.makedirs(target_dir)
    source_file = os.path.join(source_dir, f'{entry}.yaml')
    if os.path.exists(os.path.join(source_dir, f'{entry}_Classical.yaml')):
        source_file = os.path.join(source_dir, f'{entry}_Classical.yaml')

    domain = list()
    domain_keyword = list()
    domain_suffix = list()
    ip_cidr = list()
    process_name = list()

    found_payload = False
    with open(source_file, 'r', encoding='utf-8') as file:
        for line in file:
            if 'payload:' in line.strip():
                found_payload = True
                continue
            if not found_payload:
                continue
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            if not line.startswith('- '):
                logging.warning(f'{entry}: skip unexpected line: {line}')
                continue
            splits = line[2:].split(',')
            if len(splits) < 2:
                logging.warning(f'{entry}: skip malformed rule: {line}')
                continue
            rule_type = splits[0]
            rule_content = splits[1]
            if rule_type == 'DOMAIN':
                domain.append(rule_content)
            elif rule_type == 'DOMAIN-SUFFIX':
                domain_suffix.append(rule_content)
            elif rule_type == 'DOMAIN-KEYWORD':
                domain_keyword.append(rule_content)
            elif rule_type == 'IP-CIDR' or rule_type == 'IP-CIDR6':
                ip_cidr.append(rule_content)    
            elif rule_type == 'IP-ASN':
                ip_cidr.extend(asn_v4[int(rule_content)])
                ip_cidr.extend(asn_v6[int(rule_content)])
            elif rule_type == 'PROCESS-NAME':
                process_name.append(rule_content)
            else:
                logging.warning(f'Unknown rule type { rule_type }')

    write_rule_set(entry, target_dir, domain, domain_keyword, domain_suffix, ip_cidr, process_name)


def write_rule_set(entry, target_dir, domain, domain_keyword, domain_suffix, ip_cidr, process_name):
    fields = {
        'domain': domain,
        'domain_keyword': domain_keyword,
        'domain_suffix': domain_suffix,
        'ip_cidr': ip_cidr,
        'process_name': process_name,
    }
    apply_exclude(entry, fields)
    rule_content = RuleSet(fields['domain'], fields['domain_keyword'], fields['domain_suffix'], fields['ip_cidr'], fields['process_name'])
    target_file = os.path.join(target_dir, f'{entry}.json')
    with open(target_file, 'w') as json_file:
        json.dump(rule_content, json_file, default=lambda obj: obj.__dict__, sort_keys=True, indent=2)
    write_readme(entry, target_dir)


def write_readme(entry, target_dir):
    readme_file = os.path.join(target_dir, 'README.md')
    with open(readme_file, 'w') as readme:
        readme.write(f'# {entry}\n\n#### 规则链接\n\n**Github**\nhttps://raw.githubusercontent.com/{repo}/main/rule/{entry}/{entry}.srs\n\n**CDN**\nhttps://cdn.jsdelivr.net/gh/{repo}@main/rule/{entry}/{entry}.srs')


# ─────────────────────────── 自定义规则集 ───────────────────────────
# 上游没有的规则集写在 custom/<名字>.json (sing-box 规则集源文件格式), 生成时复制到 rule/<名字>/,
# 再由 compile.sh 编译成 .srs. rule/ 每次都整个重建, 直接往 rule/ 里加的文件第二天就没了.
# 名字不能跟上游生成的规则集重名; 排除名单 (EXCLUDE) 不作用于自定义规则集, 要删条目直接改 custom/ 里的文件.
CUSTOM_DIR = 'custom'


def add_custom():
    source_folder = os.path.join(current_dir, CUSTOM_DIR)
    if not os.path.isdir(source_folder):
        return
    target_folder = os.path.join(current_dir, 'rule')
    for name in sorted(os.listdir(source_folder)):
        if not name.endswith('.json'):
            continue
        entry = name[:-len('.json')]
        target_dir = os.path.join(target_folder, entry)
        if os.path.exists(target_dir):
            logging.critical(f'{CUSTOM_DIR}/{name}: upstream already has a rule-set named {entry!r}, rename the custom one')
            exit(1)
        with open(os.path.join(source_folder, name), encoding='utf-8') as file:
            try:
                content = json.load(file)
            except json.JSONDecodeError as e:
                logging.critical(f'{CUSTOM_DIR}/{name}: invalid JSON: {e}')
                exit(1)
        if not isinstance(content, dict) or not isinstance(content.get('version'), int) \
                or not isinstance(content.get('rules'), list) or not content['rules']:
            logging.critical(f'{CUSTOM_DIR}/{name}: needs an integer "version" and a non-empty "rules" list')
            exit(1)
        os.makedirs(target_dir)
        with open(os.path.join(target_dir, f'{entry}.json'), 'w') as json_file:
            json.dump(content, json_file, sort_keys=True, indent=2)
        write_readme(entry, target_dir)
        logging.info(f'custom rule-set {entry}: copied from {CUSTOM_DIR}/{name}')


extra_surge_conf = {}
def translate_extra():
    logging.info('translating extra surge rule...')
    target_folder = os.path.join(current_dir, 'rule')
    for k, v in extra_surge_conf.items():
        source_file = os.path.join(current_dir, f'{k}.conf')
        response = requests.get(v, headers=headers)
        if response.status_code == 200:
            with open(source_file, 'wb') as file:
                file.write(response.content)
            logging.info(f'downloading {k}.conf complete')
        else:
            logging.critical(f'downloading {k}.conf error, error code {response.status_code}')
            exit(1)

        domain = list()
        domain_keyword = list()
        domain_suffix = list()
        ip_cidr = list()
        process_name = list()

        with open(source_file, 'r', encoding='utf-8') as file:
            for line in file:
                if len(line.strip()) == 0:
                    continue
                if line.startswith('#'):
                    continue
                splits = line.strip().split(',')
                rule_type = splits[0]
                rule_content = splits[1]
                if rule_type == 'DOMAIN':
                    domain.append(rule_content)
                elif rule_type == 'DOMAIN-SUFFIX':
                    domain_suffix.append(rule_content)
                elif rule_type == 'DOMAIN-KEYWORD':
                    domain_keyword.append(rule_content)
                elif rule_type == 'IP-CIDR' or rule_type == 'IP-CIDR6':
                    ip_cidr.append(rule_content)    
                elif rule_type == 'IP-ASN':
                    ip_cidr.extend(asn_v4[int(rule_content)])
                    ip_cidr.extend(asn_v6[int(rule_content)])
                elif rule_type == 'PROCESS-NAME':
                    process_name.append(rule_content)
                elif rule_type == 'USER-AGENT':
                    pass
                else:
                    logging.warning(f'Unknown rule type { rule_type }')
        target_dir = os.path.join(target_folder, k)
        os.makedirs(target_dir)
        write_rule_set(k, target_dir, domain, domain_keyword, domain_suffix, ip_cidr, process_name)

def post_clean():
    shutil.rmtree(os.path.join(current_dir, 'asn'))
    shutil.rmtree(os.path.join(current_dir, 'ios_rule_script'))
    os.remove(os.path.join(current_dir, 'asn.zip'))
    os.remove(os.path.join(current_dir, 'ios_rule_script.zip'))
    for key in extra_surge_conf:
        os.remove(os.path.join(current_dir, f'{key}.conf'))

def main():
    check_exclude_config()
    init()
    download_source_repo()
    translate_rule()
    translate_extra()
    add_custom()
    for entry in sorted(set(EXCLUDE) - applied_excludes):
        logging.warning(f'EXCLUDE[{entry!r}]: no rule-set with this name was generated')
    post_clean()

if __name__ == "__main__":
    main()
