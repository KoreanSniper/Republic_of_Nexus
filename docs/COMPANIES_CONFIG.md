# 삭제 전 기업 설정 명세

실행 파일이 아닌 보관 명세다. 기업 시스템은 제거되었으며 이 설정을 읽지 않는다.

```json
{
  "registration_fee": 200,
  "minimum_capital": 500,
  "maximum_owned": 3,
  "specializations": {
    "1": {
      "industry": "행정·서비스",
      "products": [
        "행정 서비스",
        "교육",
        "컨설팅"
      ]
    },
    "2": {
      "industry": "농업",
      "products": [
        "밀",
        "감자",
        "목재",
        "식품"
      ]
    },
    "3": {
      "industry": "금융",
      "products": [
        "금융 서비스",
        "기업 투자"
      ]
    },
    "4": {
      "industry": "문화·예술",
      "products": [
        "예술품",
        "디자인",
        "콘텐츠"
      ]
    },
    "5": {
      "industry": "광업",
      "products": [
        "철광석",
        "구리광석",
        "석탄"
      ]
    },
    "6": {
      "industry": "관광",
      "products": [
        "숙박",
        "관광 상품",
        "휴양 서비스"
      ]
    },
    "7": {
      "industry": "제조업",
      "products": [
        "철강",
        "기계",
        "공산품"
      ]
    },
    "8": {
      "industry": "기술·연구",
      "products": [
        "전자부품",
        "컴퓨터",
        "소프트웨어"
      ]
    },
    "9": {
      "industry": "물류·운송",
      "products": [
        "화물 운송",
        "창고 서비스"
      ]
    },
    "10": {
      "industry": "상업·유통",
      "products": [
        "소비재",
        "상품 유통"
      ]
    }
  },
  "specialization_benefits": {
    "enabled": true,
    "time_percent": 80,
    "cost_percent": 80,
    "quantity_percent": 100,
    "facility_price_percent": 100,
    "input_percent": 100
  },
  "facility_purchase_destination": "treasury",
  "facility_operating_destination": "treasury",
  "external_facility_installation": {
    "allowed": false,
    "require_branch": true
  },
  "facility_maintenance": 0,
  "facility_electricity": 0,
  "facility_disposal": null,
  "automatic_production": null,
  "facility_types": [
    {
      "kind": "농장",
      "products": [
        "밀",
        "감자"
      ],
      "specialized_department": 2,
      "industry": "농업",
      "price": 300,
      "maximum_owned": "unlimited",
      "maximum_output_per_job": "unlimited",
      "operating_cost": null,
      "staffing_policy": {
        "minimum_staff": 0,
        "allow_unstaffed": true
      }
    },
    {
      "kind": "벌목장",
      "products": [
        "목재"
      ],
      "specialized_department": 2,
      "industry": "농업",
      "price": 400,
      "maximum_owned": "unlimited",
      "maximum_output_per_job": "unlimited",
      "operating_cost": null,
      "staffing_policy": {
        "minimum_staff": 0,
        "allow_unstaffed": true
      }
    },
    {
      "kind": "철광산",
      "products": [
        "철광석"
      ],
      "specialized_department": 5,
      "industry": "광업",
      "price": 600,
      "maximum_owned": "unlimited",
      "maximum_output_per_job": "unlimited",
      "operating_cost": null,
      "staffing_policy": {
        "minimum_staff": 0,
        "allow_unstaffed": true
      }
    },
    {
      "kind": "구리광산",
      "products": [
        "구리광석"
      ],
      "specialized_department": 5,
      "industry": "광업",
      "price": 700,
      "maximum_owned": "unlimited",
      "maximum_output_per_job": "unlimited",
      "operating_cost": null,
      "staffing_policy": {
        "minimum_staff": 0,
        "allow_unstaffed": true
      }
    },
    {
      "kind": "탄광",
      "products": [
        "석탄"
      ],
      "specialized_department": 5,
      "industry": "광업",
      "price": 500,
      "maximum_owned": "unlimited",
      "maximum_output_per_job": "unlimited",
      "operating_cost": null,
      "staffing_policy": {
        "minimum_staff": 0,
        "allow_unstaffed": true
      }
    },
    {
      "kind": "제분소",
      "products": [
        "밀가루"
      ],
      "specialized_department": 2,
      "industry": "농업",
      "price": 400,
      "maximum_owned": "unlimited",
      "maximum_output_per_job": "unlimited",
      "operating_cost": null,
      "staffing_policy": {
        "minimum_staff": 0,
        "allow_unstaffed": true
      }
    },
    {
      "kind": "제빵공장",
      "products": [
        "빵"
      ],
      "specialized_department": 2,
      "industry": "농업",
      "price": 500,
      "maximum_owned": "unlimited",
      "maximum_output_per_job": "unlimited",
      "operating_cost": null,
      "staffing_policy": {
        "minimum_staff": 0,
        "allow_unstaffed": true
      }
    },
    {
      "kind": "제련소",
      "products": [
        "철강",
        "구리"
      ],
      "specialized_department": 7,
      "industry": "제조업",
      "price": 1000,
      "maximum_owned": "unlimited",
      "maximum_output_per_job": "unlimited",
      "operating_cost": null,
      "staffing_policy": {
        "minimum_staff": 0,
        "allow_unstaffed": true
      }
    },
    {
      "kind": "기계공장",
      "products": [
        "기계"
      ],
      "specialized_department": 7,
      "industry": "제조업",
      "price": 1500,
      "maximum_owned": "unlimited",
      "maximum_output_per_job": "unlimited",
      "operating_cost": null,
      "staffing_policy": {
        "minimum_staff": 0,
        "allow_unstaffed": true
      }
    },
    {
      "kind": "전자부품공장",
      "products": [
        "전자부품"
      ],
      "specialized_department": 8,
      "industry": "기술·연구",
      "price": 2000,
      "maximum_owned": "unlimited",
      "maximum_output_per_job": "unlimited",
      "operating_cost": null,
      "staffing_policy": {
        "minimum_staff": 0,
        "allow_unstaffed": true
      }
    },
    {
      "kind": "컴퓨터공장",
      "products": [
        "컴퓨터"
      ],
      "specialized_department": 8,
      "industry": "기술·연구",
      "price": 3000,
      "maximum_owned": "unlimited",
      "maximum_output_per_job": "unlimited",
      "operating_cost": null,
      "staffing_policy": {
        "minimum_staff": 0,
        "allow_unstaffed": true
      }
    },
    {
      "kind": "물류센터",
      "products": [],
      "services": [
        "상품 보관",
        "운송"
      ],
      "specialized_department": 9,
      "industry": "물류·운송",
      "price": 800,
      "maximum_owned": "unlimited",
      "maximum_output_per_job": "unlimited",
      "operating_cost": null,
      "staffing_policy": {
        "minimum_staff": 0,
        "allow_unstaffed": true
      }
    }
  ],
  "primary_production": [
    {
      "key": "raw_wheat",
      "item": "밀",
      "facility_kind": "농장",
      "quantity": 20,
      "duration_seconds": 600,
      "depletion": {
        "mode": "none"
      },
      "production_limit": "unlimited",
      "operating_cost": 10
    },
    {
      "key": "raw_potato",
      "item": "감자",
      "facility_kind": "농장",
      "quantity": 15,
      "duration_seconds": 600,
      "depletion": {
        "mode": "none"
      },
      "production_limit": "unlimited",
      "operating_cost": 10
    },
    {
      "key": "raw_wood",
      "item": "목재",
      "facility_kind": "벌목장",
      "quantity": 10,
      "duration_seconds": 900,
      "depletion": {
        "mode": "none"
      },
      "production_limit": "unlimited",
      "operating_cost": 15
    },
    {
      "key": "raw_iron_ore",
      "item": "철광석",
      "facility_kind": "철광산",
      "quantity": 10,
      "duration_seconds": 900,
      "depletion": {
        "mode": "none"
      },
      "production_limit": "unlimited",
      "operating_cost": 20
    },
    {
      "key": "raw_copper_ore",
      "item": "구리광석",
      "facility_kind": "구리광산",
      "quantity": 10,
      "duration_seconds": 1200,
      "depletion": {
        "mode": "none"
      },
      "production_limit": "unlimited",
      "operating_cost": 25
    },
    {
      "key": "raw_coal",
      "item": "석탄",
      "facility_kind": "탄광",
      "quantity": 15,
      "duration_seconds": 900,
      "depletion": {
        "mode": "none"
      },
      "production_limit": "unlimited",
      "operating_cost": 15
    }
  ],
  "raw_material_supply": null,
  "goods_trade_tax": null,
  "service_pricing": null,
  "transport_pricing": null,
  "salary_periods": [],
  "salary_insufficient_policy": null,
  "dissolution_policy": null,
  "corporate_tax_policy": null,
  "dividend_policy": null,
  "recipes": [
    {
      "key": "steel",
      "name": "철강 생산",
      "inputs": {
        "철광석": 3,
        "석탄": 1
      },
      "outputs": {
        "철강": 2
      },
      "duration_seconds": 600,
      "facility_kind": "제련소",
      "operating_cost": 5
    },
    {
      "key": "machine",
      "name": "기계 생산",
      "inputs": {
        "철강": 5,
        "구리": 2
      },
      "outputs": {
        "기계": 1
      },
      "duration_seconds": 1800,
      "facility_kind": "기계공장",
      "operating_cost": 20
    },
    {
      "key": "flour",
      "name": "밀가루 생산",
      "inputs": {
        "밀": 3
      },
      "outputs": {
        "밀가루": 2
      },
      "duration_seconds": 300,
      "facility_kind": "제분소",
      "operating_cost": 2
    },
    {
      "key": "bread",
      "name": "빵 생산",
      "inputs": {
        "밀가루": 2
      },
      "outputs": {
        "빵": 5
      },
      "duration_seconds": 300,
      "facility_kind": "제빵공장",
      "operating_cost": 3
    },
    {
      "key": "electronics",
      "name": "전자부품 생산",
      "inputs": {
        "구리": 3,
        "철강": 1
      },
      "outputs": {
        "전자부품": 2
      },
      "duration_seconds": 900,
      "facility_kind": "전자부품공장",
      "operating_cost": 10
    },
    {
      "key": "computer",
      "name": "컴퓨터 생산",
      "inputs": {
        "전자부품": 5,
        "철강": 2
      },
      "outputs": {
        "컴퓨터": 1
      },
      "duration_seconds": 1800,
      "facility_kind": "컴퓨터공장",
      "operating_cost": 25
    },
    {
      "key": "copper",
      "name": "구리 생산",
      "inputs": {
        "구리광석": 3,
        "석탄": 1
      },
      "outputs": {
        "구리": 2
      },
      "duration_seconds": 600,
      "facility_kind": "제련소",
      "operating_cost": 5
    }
  ],
  "policy_version": 2,
  "maximum_facilities": 10,
  "operating_cost_source": "recipe",
  "goods": [
    {
      "id": "wheat",
      "name": "밀",
      "category": "원자재"
    },
    {
      "id": "potato",
      "name": "감자",
      "category": "원자재"
    },
    {
      "id": "wood",
      "name": "목재",
      "category": "원자재"
    },
    {
      "id": "iron_ore",
      "name": "철광석",
      "category": "원자재"
    },
    {
      "id": "copper_ore",
      "name": "구리광석",
      "category": "원자재"
    },
    {
      "id": "coal",
      "name": "석탄",
      "category": "원자재"
    },
    {
      "id": "steel",
      "name": "철강",
      "category": "가공품"
    },
    {
      "id": "copper",
      "name": "구리",
      "category": "가공품"
    },
    {
      "id": "machine",
      "name": "기계",
      "category": "가공품"
    },
    {
      "id": "flour",
      "name": "밀가루",
      "category": "가공품"
    },
    {
      "id": "bread",
      "name": "빵",
      "category": "가공품"
    },
    {
      "id": "electronics",
      "name": "전자부품",
      "category": "가공품"
    },
    {
      "id": "computer",
      "name": "컴퓨터",
      "category": "가공품"
    }
  ],
  "goods_trade_policy": {
    "enabled": true,
    "tax_bps": 300,
    "tax_payer": "seller",
    "same_region_only": true,
    "rounding": "economy_policy"
  },
  "cargo_policy": {
    "enabled": true,
    "vehicle": "화물차",
    "base_price": 5,
    "price_per_100km_per_10_items": 2,
    "base_time_seconds": 30,
    "time_per_100km_seconds": 30,
    "maximum_quantity": 500,
    "concurrent_per_center": 1,
    "payer": "shipper",
    "payee": "carrier",
    "receiver_acceptance": true,
    "cancel_after_start": false,
    "refund_after_start": false,
    "third_party_only": true,
    "storage_limit": null,
    "self_transport_cost": null,
    "distance_rates_path": "config/transport_rates.json"
  },
  "shop_policy": {
    "enabled": true,
    "registration_fee": 100,
    "maximum_per_operator": 3,
    "cash_account": "operator",
    "consumer_trade_tax_bps": 300,
    "tax_payer": "seller",
    "additional_fee": 0,
    "close_return_stock": true,
    "registration_fee_refund": false,
    "transfer_requires_acceptance": true,
    "same_region_only": true
  },
  "consumption_policy": {
    "enabled": true,
    "goods": [
      "potato",
      "bread"
    ],
    "currency_reward": 0,
    "missing_consumption_penalty": false
  },
  "procurement_policy": {
    "enabled": true,
    "owner_only": true,
    "tax_bps": 300,
    "tax_payer": "seller",
    "automatic": false,
    "funding": "treasury"
  }
}
```
