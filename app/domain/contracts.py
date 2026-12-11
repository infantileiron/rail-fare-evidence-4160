PROFILE = {"title": "雁行城际·车票例外受理引证", "summary": "雁行城际的联程客服每天处理停运改签、提前到站和有约一程票。旧表只按票种抄规定，跨段车票容易借用另一段的免手续费条款，过期通知仍被引用。",
           "direction": "规则检索与分段车票适用证据", "object": "城际联票各乘车区段的异常改签条款",
           "outcome": "按行程区段出具适用改签方式和当前签发页码",
           "workflow": ["07:55 导入联程票目和当天值班通知。", "08:10 查 K12 停运后的双区段手续费。",
                        "08:20 缺少票种或日期时补齐查询。", "09:00 检查同一有效期是否有相互冲突的细则。",
                        "09:15 签发区段替代通知并确认取代旧公报。", "09:20 重新回查旧页码并将当前页码交给售票员。"]}
BASE = {"kind": "rule", "product": "through", "cause": "cancelled", "valid_from": 200, "expires": 600,
        "source": "OCN-4", "revision": 1, "state": "current", "allow": "waive", "priority": 2}
RECORDS = [
    {**BASE, "id": "RF-11", "leg": "ORCH-CITY", "locator": "4.2", "source": "OCN-5", "priority": 3},
    {**BASE, "id": "RF-12", "leg": "CITY-BAY", "locator": "4.3", "allow": "use_same_day"},
    {**BASE, "id": "RF-13", "leg": "*", "locator": "4.1", "priority": 1, "allow": "counter_review"},
    {**BASE, "id": "RF-14", "leg": "*", "locator": "7.2", "product": "single", "cause": "early",
     "allow": "pay_difference"},
    {**BASE, "id": "RF-15", "leg": "CITY-BAY", "locator": "8.9", "source": "MORN-9", "priority": 3,
     "valid_from": 250, "expires": 300, "allow": "waive"},
]
POLICY = {"day": 400, "links": ["ORCH-CITY", "CITY-BAY", "CITY-HILL"], "products": ["through", "single"],
          "causes": {"train cancelled": "cancelled", "early arrival": "early", "cancelled": "cancelled"}}
OTHER_POLICY = {**POLICY, "day": 410}
MAIN = {"text": "train cancelled", "product": "through", "legs": ["ORCH-CITY", "CITY-BAY"], "day": 400}
DEMOS = [(MAIN, "RF-11"), ({**MAIN, "legs": ["CITY-BAY"], "day": 260}, "RF-15"),
         ({**MAIN, "day": 600}, None), ({**MAIN, "legs": ["CITY-HILL"]}, "RF-13"),
         ({**MAIN, "text": "early arrival", "product": "single"}, "RF-14")]
COMMANDS = {"replace_notice": "按乘车区段、源文档与行版本签发新版通知。",
            "retire_exception": "撤回待核条款，同时保留源版本和撤回理由。"}
PUBLISHER_COMMANDS = set(COMMANDS)
