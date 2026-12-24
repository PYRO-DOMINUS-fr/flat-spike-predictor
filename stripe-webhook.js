const Stripe = require("stripe");
const { createClient } = require("@supabase/supabase-js");
exports.handler = async (event) => {
 const stripe=new Stripe(process.env.STRIPE_SECRET_KEY);
 let evt;
 try { evt=stripe.webhooks.constructEvent(event.body,event.headers["stripe-signature"],process.env.STRIPE_WEBHOOK_SECRET); }
 catch(e){return {statusCode:400,body:`Webhook Error: ${e.message}`};}
 const sb=createClient(process.env.SUPABASE_URL,process.env.SUPABASE_SERVICE_ROLE_KEY);
 const obj=evt.data.object;
 if(["checkout.session.completed","customer.subscription.updated","customer.subscription.deleted"].includes(evt.type)){
   let sub=obj;
   if(evt.type==="checkout.session.completed"){
     const userId=obj.client_reference_id;
     if(obj.subscription){
       sub=await stripe.subscriptions.retrieve(obj.subscription);
       if(userId) await sb.from("subscriptions").upsert({user_id:userId,stripe_customer_id:String(obj.customer),stripe_subscription_id:String(sub.id),status:sub.status,current_period_end:new Date(sub.current_period_end*1000).toISOString(),updated_at:new Date().toISOString()});
     }
   } else {
     const customer=String(obj.customer);
     const {data:existing}=await sb.from("subscriptions").select("user_id").eq("stripe_customer_id",customer).maybeSingle();
     if(existing) await sb.from("subscriptions").update({status:obj.status,current_period_end:obj.current_period_end?new Date(obj.current_period_end*1000).toISOString():null,stripe_subscription_id:String(obj.id),updated_at:new Date().toISOString()}).eq("user_id",existing.user_id);
   }
 }
 return {statusCode:200,body:JSON.stringify({received:true})};
};