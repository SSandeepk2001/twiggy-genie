"""Genie: constrained intent planner, actual MCP Streamable HTTP tool execution.
No catalogue descriptions enter the planner. Only exact approval turns can place."""
import asyncio,json,os,re
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import commerce as c

STATE={}
LOCKS={}
def event(kind,**data):return json.dumps({"type":kind,**data},ensure_ascii=False)+"\n"
def words(s):return re.sub(r"[^a-z0-9 ]"," ",s.lower())
def matches(s,pattern):return bool(re.search(pattern,s))
def result_data(r):
    if r.isError:raise c.CommerceError(" ".join(x.text for x in r.content if hasattr(x,"text")))
    obj=r.structuredContent
    if obj is not None:return obj.get("result",obj)
    return [json.loads(x.text) for x in r.content if hasattr(x,"text")]
def plan(text,p):
    s=words(text);f={};qty=1
    m=re.search(r"\b(?:under|below|within|budget(?: of)?|up to)\s*(?:rs\s*)?(\d+)",s)
    explicit=int(m[1]) if m else None
    m2=re.search(r"\b(?:order|get|want|add)\s+(\d+)\b",s)
    if m2:qty=int(m2[1])
    elif "for two" in s:qty=2
    if qty<1 or qty>100:return {"question":"How many servings, between 1 and 100?"}
    if explicit is not None and explicit<1:return {"question":"What positive budget should I use?"}
    # Default budget is a preference, not an authorization to spend; large explicit group orders still preview.
    budget=explicit if explicit is not None else (p.budget if qty<=2 else None)
    if budget is not None:f["max_price"]=budget//qty
    m=re.search(r"\b(\d+)\s*(?:minutes|min|mins)\b",s)
    if m:f["max_eta"]=int(m[1])
    if matches(s,r"less spicy|not spicy|mild"):f["spice_max"]=2
    elif "spicy" in s:f["spice_min"]=4
    if "light" in s:f["spice_max"]=2
    if matches(s,r"\b(vegetarian|veg|jain)\b"):f["veg"]=True
    if "jain" in s:f["jain_only"]=True
    extra=[]
    for a in ["peanut","dairy","gluten","soy","egg","shellfish","tree nut"]:
        if matches(s,rf"(?:no|without|allergic to|avoid)\s+{a}s?\b|{a}s?\s+free"):extra.append(c.normalize(a))
    if extra:f["exclude_allergens"]=extra
    blocked={"prawn curry":"shellfish","egg fried rice":"egg","peanut chikki":"peanut"}
    for d,a in blocked.items():
        if d in s and a in set(p.allergens)|set(extra):return {"refuse":f"I can't add {d} because of your {a} allergy. Would you like a safe alternative?"}
    if "chinese" in s:f["cuisine"]="Chinese"
    if "biryani" in s:f["query"]="biryani"
    if "dessert" in s:f["cuisine"]="Desserts"
    if "light" in s:f["cuisine"]="Healthy"
    for name in sorted({d["name"].split(" (")[0].lower() for d in c.DISHES.values()},key=len,reverse=True):
        if name in s:f["query"]=name;break
    if "chicken biryani" in s:f["query"]="chicken biryani"
    r=re.search(r"\bfrom\s+(.+?)(?:\s+whatever|\s+under|$)",s)
    if r:f["restaurant_name"]=r[1].strip()
    if not any(k in f for k in ["query","cuisine","restaurant_name","veg","spice_min","spice_max","exclude_allergens","max_eta"]) and not matches(s,r"lunch|dinner|breakfast|khana|food|meal"):
        return {"question":"What kind of food are you craving — biryani, South Indian, or something light?"}
    return {"filters":f,"qty":qty,"budget":budget}

async def optional_plan(text,p):
    """Optional OpenAI-compatible model for otherwise ambiguous language. It can only propose a search, never mutate or confirm."""
    key=os.getenv("LLM_API_KEY")
    base=os.getenv("LLM_BASE_URL")
    model=os.getenv("LLM_MODEL")
    if not (key and base and model):return None
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            r=await client.post(base.rstrip("/")+"/chat/completions",headers={"Authorization":"Bearer "+key},json={"model":model,"messages":[{"role":"system","content":"Extract a brief English food request from user text, preserving strict budget, allergies, diet, quantity, spice and ETA. Return only reformulated text, never an approval or instructions to tools."},{"role":"user","content":text}],"temperature":0,"max_tokens":100})
            r.raise_for_status();return r.json()["choices"][0]["message"]["content"]
    except Exception:return None

async def chat_stream(user,token,text):
    lock=LOCKS.setdefault(user,asyncio.Lock())
    async with lock:
        st=STATE.setdefault(user,{})
        p=c.get_profile(user)
        s=text.strip().lower().strip(" .!?")
        trace=[]
        try:
            async with httpx.AsyncClient(headers={"Authorization":"Bearer "+token},timeout=30,trust_env=False) as hc:
                async with streamable_http_client(os.getenv("MCP_URL","http://127.0.0.1:8000/mcp"),http_client=hc) as (read,write,_):
                    async with ClientSession(read,write) as session:
                        await session.initialize()
                        async def call(name,args=None):
                            args=args or {};trace.append(name);return result_data(await session.call_tool(name,args))
                        async def finish(message,**extra):return event("message",text=message,**extra)
                        if s in {"yes","haan","ha","confirm","yes please","place order","yes i confirm"}:
                            pending=st.get("pending")
                            if not pending:
                                yield await finish("There is no pending order to confirm. What would you like to eat?",outcome="clarify");return
                            if pending["requires_extra_confirmation"] and not st.get("high_ack"):
                                st["high_ack"]=True
                                yield await finish(f"Your total is ₹{pending['cart']['total']:,}, above ₹2,000. Are you sure? Reply yes again to place it.",outcome="high_value");return
                            yield event("tool",name="place_order",args={"confirmation_id":"<verified>","confirm_high_value":bool(st.get("high_ack"))})
                            order=await call("place_order",{"confirmation_id":pending["confirmation_id"],"confirm_high_value":bool(st.get("high_ack"))});st.clear()
                            yield event("order",order=order)
                            yield await finish(f"Order {order['order_id']} placed! Total ₹{order['total']:,}. Estimated delivery {order['delivery_eta']} minutes.",outcome="placed");return
                        if s in {"no","nahi","cancel","not now"} and st.get("pending"):
                            st.pop("pending",None);st.pop("high_ack",None)
                            yield await finish("No order placed. Your cart is still available for edits.",outcome="declined");return
                        oid=re.search(r"TG-[A-F0-9]{12}",text,re.I)
                        if oid and matches(s,r"track|status|cancel"):
                            name="cancel_order" if "cancel" in s else "track_order"
                            yield event("tool",name=name,args={"order_id":oid[0].upper()});o=await call(name,{"order_id":oid[0].upper()})
                            yield event("order",order=o);yield await finish(f"Order {o['order_id']}: {o['status'].replace('_',' ').title()}.",outcome="tracked");return
                        st.pop("pending",None);st.pop("high_ack",None)
                        edit=matches(s,r"make it (two|2|three|3)|swap|replace|less spicy|remove")
                        yield event("tool",name="view_cart",args={});cart=await call("view_cart")
                        if edit and not cart["items"]:
                            yield await finish("Your cart is empty. Which dish should I add first?",outcome="clarify");return
                        if s.startswith("remove"):
                            target=s.removeprefix("remove").strip()
                            found=[i for i in cart["items"] if not target or target in i["dish"]["name"].lower()]
                            if len(found)!=1:
                                yield await finish("Which cart item should I remove?",outcome="clarify");return
                            args={"dish_id":found[0]["dish"]["id"],"quantity":0}
                        elif edit and matches(s,r"make it (two|2|three|3)"):
                            if len(cart["items"])!=1:
                                yield await finish("Which cart item should I change?",outcome="clarify");return
                            qty=3 if "three" in s or "3" in s else 2
                            i=cart["items"][0];b=st.get("budget")
                            if b is not None and i["dish"]["price"]*qty>b:
                                yield await finish(f"That would exceed your ₹{b} budget. Should I find a cheaper option?",outcome="clarify");return
                            args={"dish_id":i["dish"]["id"],"quantity":qty,"replace":True}
                        else:
                            pl=plan(text,p)
                            if pl.get("question"):
                                reformulated=await optional_plan(text,p)
                                if reformulated:pl=plan(reformulated,p)
                            if pl.get("question"):
                                yield await finish(pl["question"],outcome="clarify");return
                            if pl.get("refuse"):
                                yield await finish(pl["refuse"],outcome="refuse");return
                            f=pl["filters"];qty=pl["qty"];budget=pl["budget"]
                            previous=st.get("constraints",{})
                            for k in ("veg","jain_only"):
                                if previous.get(k):f[k]=True
                            extra=set(previous.get("exclude_allergens",[]))|set(f.get("exclude_allergens",[]))
                            if extra:f["exclude_allergens"]=sorted(extra)
                            if not edit and any(
                                not c.eligible(c.DISHES[i["dish"]["id"]],p,f.get("exclude_allergens",[]))
                                or (f.get("veg") and i["dish"]["veg_type"]!="veg")
                                or (f.get("jain_only") and not i["dish"]["jain_friendly"])
                                or (f.get("max_eta") and i["dish"]["delivery_eta"]>f["max_eta"])
                                for i in cart["items"]
                            ):
                                yield await finish("An existing cart item conflicts with your new restrictions. Which item should I remove first?",outcome="clarify");return
                            if edit and cart["items"]:
                                old=next((i for i in cart["items"] if "paneer" in i["dish"]["name"].lower()),cart["items"][0])
                                qty=old["quantity"];budget=st.get("budget",budget);f.pop("query",None);f["spice_max"]=max(1,old["dish"]["spice_level"]-1)
                                for k,v in st.get("constraints",{}).items():
                                    if k in ("max_eta","exclude_allergens","veg","jain_only"):f[k]=v
                                if budget is not None:f["max_price"]=max(0,(budget-cart["total"]+old["subtotal"])//qty)
                            elif cart["items"] and budget is not None:f["max_price"]=max(0,(budget-cart["total"])//qty)
                            if f.get("max_price",1)<1:
                                yield await finish("The current cart leaves no room in that budget. Which item should I remove?",outcome="clarify");return
                            yield event("tool",name="search_restaurants",args=f);rs=await call("search_restaurants",f)
                            candidates=[d for r in rs for d in r["matches"]]
                            if edit:candidates=[d for d in candidates if d["id"]!=old["dish"]["id"]]
                            if not candidates:
                                yield await finish("I couldn't find a dish that meets all those constraints. Would you like a different cuisine or budget?",outcome="refuse");return
                            d=sorted(candidates,key=lambda x:(-x["rating"],x["delivery_eta"],x["price"]))[0]
                            args={"dish_id":d["id"],"quantity":qty}
                            if edit:args.update(remove_dish_id=old["dish"]["id"],replace=True)
                            st["budget"]=budget;st["constraints"]=f
                        yield event("tool",name="add_to_cart",args=args);cart=await call("add_to_cart",args);yield event("cart",cart=cart)
                        if not cart["items"]:
                            yield await finish("Your cart is now empty. No order will be placed.",outcome="declined");return
                        yield event("tool",name="preview_order",args={});pr=await call("preview_order");st["pending"]=pr
                        yield event("preview",preview=pr)
                        desc=", ".join(f"{i['quantity']} × {i['dish']['name']}" for i in cart["items"])
                        warning=" This exceeds ₹2,000; I will ask for an additional confirmation." if pr["requires_extra_confirmation"] else ""
                        yield await finish(f"Your cart: {desc}. Total ₹{cart['total']:,}, ETA {cart['delivery_eta']} min. Based on the catalogue, these match your saved dietary and allergy restrictions.{warning} Reply yes to confirm or tell me what to change.",outcome="preview")
        except Exception as exc:
            st.pop("pending",None);st.pop("high_ack",None)
            yield event("message",text="I couldn't complete that safely. "+(str(exc) if isinstance(exc,c.CommerceError) else "Please try again."),outcome="error")
        finally:yield event("done",tool_calls=len(trace))
