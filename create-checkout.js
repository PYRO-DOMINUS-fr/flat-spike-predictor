const Stripe = require("stripe");
const { createClient } = require("@supabase/supabase-js");
exports.handler = async (event) => {
 if(event.httpMethod!=="POST")return {statusCode:405,body:"Method not allowed"};
 const token=(event.headers.authorization||"").replace(/^Bearer\s+/i,"");
 const sb=createClient(process.env.SUPABASE_URL,process.env.SUPABASE_ANON_KEY);
 const {data:{user},error}=await sb.auth.getUser(token);
 if(error||!user)return {statusCode:401,body:JSON.stringify({error:"Sign in required"})};
 if(!process.env.STRIPE_SECRET_KEY||!process.env.STRIPE_PRICE_ID)return {statusCode:503,body:JSON.stringify({error:"Stripe is not configured yet"})};
 const stripe=new Stripe(process.env.STRIPE_SECRET_KEY);
 const session=await stripe.checkout.sessions.create({mode:"subscription",line_items:[{price:process.env.STRIPE_PRICE_ID,quantity:1}],client_reference_id:user.id,customer_email:user.email,success_url:`${process.env.URL}/?checkout=success`,cancel_url:`${process.env.URL}/?checkout=cancel`});
 return {statusCode:200,body:JSON.stringify({url:session.url})};
};