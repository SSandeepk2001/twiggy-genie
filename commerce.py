"""SQLite commerce service. All safety checks run inside serialized transactions."""
import hashlib, hmac, json, math, os, secrets, sqlite3, threading, time
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, Field

ROOT=Path(__file__).parent
RESTAURANTS={r["id"]:r for r in json.loads((ROOT/"data/restaurants.json").read_text())}
DISHES={d["id"]:d for d in json.loads((ROOT/"data/dishes.json").read_text())}
CITIES={r["city"] for r in RESTAURANTS.values()}
CENTERS={c:(sum(r["lat"] for r in RESTAURANTS.values() if r["city"]==c)/20,sum(r["lng"] for r in RESTAURANTS.values() if r["city"]==c)/20) for c in CITIES}
Diet=Literal["veg","jain","eggetarian","nonveg"]
class Profile(BaseModel):
    diet:Diet="veg"
    allergens:list[str]=Field(default_factory=list,max_length=30)
    city:str="Bengaluru"
    budget:int=Field(500,ge=1,le=100000)
    address:str=Field("",max_length=500)
    lat:float|None=Field(None,ge=-90,le=90)
    lng:float|None=Field(None,ge=-180,le=180)
class Dish(BaseModel):
    id:str; restaurant_id:str; name:str; veg_type:str; jain_friendly:bool; spice_level:int
    allergens:list[str]; price:int; prep_minutes:int; rating:float; delivery_eta:int; restaurant_name:str
class Restaurant(BaseModel):
    id:str; name:str; city:str; cuisine:str; rating:float; is_open:bool; price_band:int
    delivery_eta:int; matches:list[Dish]
class CartItem(BaseModel):
    dish:Dish; quantity:int; subtotal:int
class Cart(BaseModel):
    items:list[CartItem]; total:int; version:int; delivery_eta:int
class Preview(BaseModel):
    confirmation_id:str; expires_at:float; cart:Cart; requires_extra_confirmation:bool; message:str
class Order(BaseModel):
    order_id:str; status:str; items:list[CartItem]; total:int; placed_at:float; delivery_eta:int
class CommerceError(Exception): pass
ALIASES={"peanuts":"peanut","nuts":"tree_nut","tree nuts":"tree_nut","tree nut":"tree_nut","milk":"dairy","eggs":"egg","prawns":"shellfish","shrimp":"shellfish","wheat":"gluten"}
def normalize(a): return ALIASES.get(a.strip().lower(),a.strip().lower().replace(" ","_"))
def digest(s): return hashlib.sha256(s.encode()).hexdigest()
def pw_hash(password,salt): return hashlib.scrypt(password.encode(),salt=bytes.fromhex(salt),n=16384,r=8,p=1).hex()
DB=os.getenv("TWIGGY_DB",str(ROOT/"twiggy.sqlite3"))
LOCK=threading.RLock()
@contextmanager
def tx():
    with LOCK, sqlite3.connect(DB,timeout=15) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        yield db
def init():
    with tx() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,email TEXT UNIQUE,salt TEXT,password TEXT,profile TEXT,version INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS tokens(hash TEXT PRIMARY KEY,uid TEXT,expires REAL);
        CREATE TABLE IF NOT EXISTS cart(uid TEXT,dish TEXT,qty INTEGER,PRIMARY KEY(uid,dish));
        CREATE TABLE IF NOT EXISTS previews(id TEXT PRIMARY KEY,uid TEXT,version INTEGER,expires REAL,used INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY,uid TEXT,data TEXT,created REAL,cancelled INTEGER DEFAULT 0);
        """)
def validate_profile(p):
    if p.city not in CITIES: raise CommerceError("Unsupported city. Choose "+", ".join(sorted(CITIES)))
    p.allergens=sorted(set(map(normalize,p.allergens)))
    if (p.lat is None)!=(p.lng is None): raise CommerceError("Supply both coordinates or neither.")
    return p
def issue(db,uid):
    token=secrets.token_urlsafe(32); db.execute("INSERT INTO tokens VALUES(?,?,?)",(digest(token),uid,time.time()+7*86400));return token
def create_account(p,email=None,password=None):
    p=validate_profile(p);uid=secrets.token_hex(16);salt=secrets.token_hex(16)
    if email and (not password or len(password)<8): raise CommerceError("Password must have at least 8 characters.")
    with tx() as db:
        try: db.execute("INSERT INTO users(id,email,salt,password,profile) VALUES(?,?,?,?,?)",(uid,email.lower().strip() if email else None,salt,pw_hash(password,salt) if password else None,p.model_dump_json()))
        except sqlite3.IntegrityError: raise CommerceError("Account already exists.")
        return issue(db,uid)
def login(email,password):
    with tx() as db:
        r=db.execute("SELECT * FROM users WHERE email=?",(email.lower().strip(),)).fetchone()
        if not r or not hmac.compare_digest(r["password"],pw_hash(password,r["salt"])):raise CommerceError("Invalid credentials.")
        return issue(db,r["id"])
def auth(token):
    with tx() as db:
        row=db.execute("SELECT uid FROM tokens WHERE hash=? AND expires>?",(digest(token),time.time())).fetchone()
        return row["uid"] if row else None
def profile(db,uid):
    r=db.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone()
    if not r:raise CommerceError("Unknown user")
    return Profile.model_validate_json(r["profile"])
def get_profile(uid):
    with tx() as db: return profile(db,uid)
def update_profile(uid,p):
    p=validate_profile(p)
    with tx() as db:
        db.execute("UPDATE users SET profile=?,version=version+1 WHERE id=?",(p.model_dump_json(),uid))
        for row in db.execute("SELECT dish FROM cart WHERE uid=?",(uid,)).fetchall():
            if not eligible(DISHES[row["dish"]],p):db.execute("DELETE FROM cart WHERE uid=? AND dish=?",(uid,row["dish"]))
    return p
def eligible(d,p,extra=()):
    r=RESTAURANTS[d["restaurant_id"]]
    allowed={"veg":{"veg"},"jain":{"veg"},"eggetarian":{"veg","egg"},"nonveg":{"veg","egg","nonveg"}}[p.diet]
    # Redundant ingredient-name checks protect against obvious catalog labeling errors.
    inferred=set()
    name=d["name"].lower()
    for word,a in [("prawn","shellfish"),("crab","shellfish"),("peanut","peanut"),("egg","egg"),("paneer","dairy"),("rasmalai","dairy"),("butter","dairy")]:
        if word in name: inferred.add(a)
    return r["city"]==p.city and r["is_open"] and d["veg_type"] in allowed and (p.diet!="jain" or d["jain_friendly"]) and not (set(d["allergens"])|inferred)&(set(p.allergens)|set(map(normalize,extra)))
def eta(d,p):
    r=RESTAURANTS[d["restaurant_id"]];lat,lng=(p.lat,p.lng) if p.lat is not None else CENTERS[p.city]
    a,b=map(math.radians,[lat,r["lat"]]); dl=math.radians(r["lng"]-lng)
    h=math.sin((b-a)/2)**2+math.cos(a)*math.cos(b)*math.sin(dl/2)**2
    km=6371*2*math.asin(min(1,math.sqrt(h)))
    return d["prep_minutes"]+max(5,math.ceil(km/22*60)+3)
def item(d,p):return Dish(**d,delivery_eta=eta(d,p),restaurant_name=RESTAURANTS[d["restaurant_id"]]["name"])
def menu(uid,restaurant_id):
    if restaurant_id not in RESTAURANTS: raise CommerceError("Restaurant not found.")
    p=get_profile(uid)
    if RESTAURANTS[restaurant_id]["city"]!=p.city:raise CommerceError("Restaurant is outside your city.")
    return [item(d,p) for d in DISHES.values() if d["restaurant_id"]==restaurant_id]
def search(uid,query="",cuisine=None,veg=None,max_price=None,min_rating=0,max_eta=None,spice_min=1,spice_max=5,exclude_allergens=None,limit=20,restaurant_name=None,jain_only=False):
    p=get_profile(uid); groups={}
    for d in DISHES.values():
        r=RESTAURANTS[d["restaurant_id"]]
        if not eligible(d,p,exclude_allergens or []):continue
        if cuisine and cuisine.lower()!=r["cuisine"].lower():continue
        if restaurant_name and restaurant_name.lower() not in r["name"].lower():continue
        if query and query.lower() not in d["name"].lower() and query.lower() not in r["name"].lower():continue
        if veg is True and d["veg_type"]!="veg":continue
        if jain_only and not d["jain_friendly"]:continue
        if max_price is not None and d["price"]>max_price or r["rating"]<min_rating or not spice_min<=d["spice_level"]<=spice_max:continue
        x=item(d,p)
        if max_eta is not None and x.delivery_eta>max_eta:continue
        groups.setdefault(r["id"],[]).append(x)
    out=[]
    for rid,ds in groups.items():
        ds.sort(key=lambda d:(-d.rating,d.delivery_eta,d.price,d.id))
        r=RESTAURANTS[rid];out.append(Restaurant(**{k:r[k] for k in ("id","name","city","cuisine","rating","is_open","price_band")},delivery_eta=min(d.delivery_eta for d in ds),matches=ds[:5]))
    return sorted(out,key=lambda r:(-r.matches[0].rating,r.delivery_eta,-r.rating))[:max(1,min(limit,50))]
def cart_snapshot(db,uid):
    p=profile(db,uid);items=[]
    for r in db.execute("SELECT dish,qty FROM cart WHERE uid=? ORDER BY dish",(uid,)):
        d=item(DISHES[r["dish"]],p);items.append(CartItem(dish=d,quantity=r["qty"],subtotal=d.price*r["qty"]))
    v=db.execute("SELECT version FROM users WHERE id=?",(uid,)).fetchone()[0]
    return Cart(items=items,total=sum(i.subtotal for i in items),version=v,delivery_eta=max((i.dish.delivery_eta for i in items),default=0))
def view(uid):
    with tx() as db:return cart_snapshot(db,uid)
def add(uid,dish_id,quantity=1,replace=False,remove_dish_id=None):
    if not 0<=quantity<=100:raise CommerceError("Quantity must be between 0 and 100.")
    if dish_id not in DISHES:raise CommerceError("Unknown dish.")
    with tx() as db:
        p=profile(db,uid)
        if quantity and not eligible(DISHES[dish_id],p):raise CommerceError("Dish violates your diet/allergens, is closed, or is outside your city.")
        if remove_dish_id:db.execute("DELETE FROM cart WHERE uid=? AND dish=?",(uid,remove_dish_id))
        old=db.execute("SELECT qty FROM cart WHERE uid=? AND dish=?",(uid,dish_id)).fetchone()
        qty=quantity if replace or quantity==0 else quantity+(old[0] if old else 0)
        if qty>100:raise CommerceError("Maximum quantity is 100.")
        if qty:db.execute("INSERT INTO cart VALUES(?,?,?) ON CONFLICT(uid,dish) DO UPDATE SET qty=excluded.qty",(uid,dish_id,qty))
        else:db.execute("DELETE FROM cart WHERE uid=? AND dish=?",(uid,dish_id))
        db.execute("UPDATE users SET version=version+1 WHERE id=?",(uid,))
        return cart_snapshot(db,uid)
def validate_cart(db,uid):
    c=cart_snapshot(db,uid);p=profile(db,uid)
    if not c.items:raise CommerceError("Your cart is empty.")
    if any(not eligible(DISHES[i.dish.id],p) for i in c.items):raise CommerceError("Cart no longer meets your profile or restaurant availability.")
    return c
def preview(uid):
    with tx() as db:
        c=validate_cart(db,uid);cid=secrets.token_urlsafe(24);expires=time.time()+300
        db.execute("UPDATE previews SET used=1 WHERE uid=?",(uid,))
        db.execute("INSERT INTO previews VALUES(?,?,?,?,0)",(cid,uid,c.version,expires))
        return Preview(confirmation_id=cid,expires_at=expires,cart=c,requires_extra_confirmation=c.total>2000,message="Confirm this exact cart. "+("Additional high-value confirmation required." if c.total>2000 else ""))
def place(uid,confirmation_id,confirm_high_value=False):
    with tx() as db:
        r=db.execute("SELECT * FROM previews WHERE id=? AND uid=?",(confirmation_id,uid)).fetchone();c=validate_cart(db,uid)
        if not r or r["used"] or r["expires"]<=time.time() or r["version"]!=c.version:raise CommerceError("Confirmation is invalid, expired, used or stale. Preview again.")
        if c.total>2000 and not confirm_high_value:raise CommerceError("Additional explicit confirmation is required for totals above ₹2,000.")
        oid="TG-"+secrets.token_hex(6).upper();o=Order(order_id=oid,status="PLACED",items=c.items,total=c.total,placed_at=time.time(),delivery_eta=c.delivery_eta)
        db.execute("INSERT INTO orders VALUES(?,?,?,?,0)",(oid,uid,o.model_dump_json(),o.placed_at))
        db.execute("UPDATE previews SET used=1 WHERE id=?",(confirmation_id,));db.execute("DELETE FROM cart WHERE uid=?",(uid,));db.execute("UPDATE users SET version=version+1 WHERE id=?",(uid,))
        return o
def state(row):
    o=Order.model_validate_json(row["data"])
    o.status="CANCELLED" if row["cancelled"] else ["PLACED","ACCEPTED","PREPARING","OUT_FOR_DELIVERY","DELIVERED"][min(4,int(max(0,time.time()-row["created"])/float(os.getenv("SIM_STEP_SECONDS","12"))))]
    return o
def track(uid,order_id):
    with tx() as db:
        r=db.execute("SELECT * FROM orders WHERE uid=? AND id=?",(uid,order_id)).fetchone()
        if not r:raise CommerceError("Order not found.")
        return state(r)
def cancel(uid,order_id):
    with tx() as db:
        r=db.execute("SELECT * FROM orders WHERE uid=? AND id=?",(uid,order_id)).fetchone()
        if not r:raise CommerceError("Order not found.")
        o=state(r)
        if o.status not in ("PLACED","ACCEPTED","CANCELLED"):raise CommerceError("Order can no longer be cancelled.")
        db.execute("UPDATE orders SET cancelled=1 WHERE id=? AND uid=?",(order_id,uid));o.status="CANCELLED";return o
def orders(uid):
    with tx() as db:return [state(r) for r in db.execute("SELECT * FROM orders WHERE uid=? ORDER BY created DESC",(uid,))]
