begin;
with p(id, price) as (values
 ('56984c56-d24e-4cde-8985-b1069fec3caa'::uuid, 380), -- Boys Summer Shirt 1-5
 ('712aa681-978a-48ba-9601-d7aaf3f94454', 450), -- Boys Summer Shirt 6-12
 ('ee722221-704b-47a6-b633-56ec3b311dec', 490), -- Boys Winter Shirt 1-12
 ('81ba39e2-18a6-401e-acc6-8663a4d24def', 420), -- Girls Summer Shirt 3-8
 ('656f60b3-e70a-47dc-b065-202ac7e5aeea', 490), -- Girls Winter Shirt 1-8
 ('23093f2e-3ae3-4f97-80b5-59eb4b2d0756', 360), -- Girls Check Tunic 1-2
 ('35233a78-b6c3-45c6-a537-24dff8442d32', 320), -- Boys Grey Shorts 1-5
 ('1d8a208d-03d9-424c-a7bb-4a7a4639ad5e', 420), -- Boys Grey Trousers 6-12
 ('1fe8e306-aca9-4913-b112-fe832667eae3', 420), -- Girls Grey Trousers 9-12
 ('feee6fe4-b450-4964-9590-2e7cb5910bbc', 360), -- Girls Divided Skirt 3-8
 ('fe1c875d-2479-4b29-a17b-06f81ca9b458', 710), -- Girls Kurta + Waistcoat 9-12
 ('b2846ca9-e245-45f2-9b75-eef8fa4b8cf0', 610), -- Girls Cardigan 9-12
 ('c66a14c2-59c2-4670-8016-b792f95fad84', 590), -- V-Neck Sweater 1-12
 ('4771d509-02e2-45ec-871b-1c5ff4a7bb9b', 640), -- Hooded Jacket FS 1-5
 ('47b552f2-2653-433b-a5c6-d39cf9f0a59a', 730), -- Hooded Jacket FS 6-12
 ('dd4202f7-7092-4344-96c7-818a16628eb4', 550), -- Hooded Jacket HS 1-5
 ('631d4476-687b-443c-979a-96e1a609dee6', 630), -- Hooded Jacket HS 6-12
 ('298da844-e0b1-4b96-bdda-6ce8f01098c4', 370), -- Coatie 1-5
 ('bb1d37df-5783-486b-ab1f-ff535ae820b2', 430), -- Coatie 6-12
 ('d5c85080-58ff-4897-8cca-76fcebcc3e06', 330), -- Track Pants 1-5
 ('cf325991-4bb9-4d59-b009-7ad57cfff203', 390), -- Track Pants 6-12
 ('5b9e00fa-365b-4787-8436-79826926476b', 410), -- PT Blue
 ('61387b0b-8a80-4eb1-816e-b15cdc23887a', 410), -- PT Green
 ('378b31bd-dc32-4b80-872c-34af9a6110e6', 410), -- PT Red
 ('dada3e8a-d96c-4f38-8d5f-5837b24e4cae', 410), -- PT Yellow
 ('d21c55be-2572-4f5d-9d68-ac62d1970e28', 65),  -- Belt
 ('61c589dc-c2b9-4209-999d-9025f09b0103', 160)  -- Socks pack of 2
)
update public.catalog_product c
   set selling_price = p.price, cost_price = round(p.price * 0.6), updated_at = now()
  from p where c.id = p.id;
select name, selling_price, cost_price from public.catalog_product where name like 'KV %' and active order by name;
select count(*) as still_placeholder from public.catalog_product where name like 'KV %' and active and selling_price <= 10;
commit;
