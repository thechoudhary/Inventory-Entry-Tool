# Inventory App Flowchart

```mermaid
flowchart TD
    A([Start app]) --> B[Read backend configuration]
    B --> C{Selected database}
    C -->|SQLite| D[(Local SQLite file)]
    C -->|MySQL| E[(MySQL database)]
    C -->|MongoDB| F[(MongoDB collections)]
    D --> G[Initialize database]
    E --> G
    F --> G
    G --> H[Show sign-in page]
    H --> I[Enter username and password]
    I --> J{Credentials valid?}
    J -->|No| K[Show sign-in error]
    K --> H
    J -->|Yes| L[Create signed-in session]
    L --> M{User role}
    M -->|Admin| N[Open Dashboard by default]
    M -->|Standard| O[Open Add Inventory by default]
    N --> P[Show available pages]
    O --> P

    P --> Q[Dashboard]
    P --> R[Inventory]
    P --> S[Add Inventory]
    P --> T[Manage Shopify]
    P --> U{Admin page?}
    U -->|Yes| V[Manage master data]
    U -->|Yes| W[User Management]
    U -->|Yes| X[Audit History]

    Q --> Q1[Load summary and recent inventory]
    Q1 --> Q2[Filter report by creator]

    R --> R1[Load inventory and product details]
    R1 --> R2[Search, filter, export, or select product]
    R2 --> R3{Edit or update selected rows?}
    R3 -->|Yes| R4[Save changes to selected database]
    R4 --> Y[Write audit record]
    R3 -->|No| R2

    S --> S1[Enter product, stock, price, and variant details]
    S1 --> S2{Amazon product URL supplied?}
    S2 -->|Yes| S3[Fetch available Amazon product details]
    S2 -->|No| S4[Continue with entered details]
    S3 --> S5[Choose Shopify category by search]
    S4 --> S5
    S5 --> S6[Preview generated SKU for each variant]
    S6 --> S7{SKU attributes conflict?}
    S7 -->|Yes| S8[Show conflict and stop save]
    S7 -->|No| S9{Matching SKU already exists?}
    S9 -->|Yes| S10[Add entered quantity to existing stock]
    S9 -->|No| S11[Create inventory record]
    S10 --> Y
    S11 --> Y

    T --> T1[Select products and variants to push]
    T1 --> T2[Build Shopify product and inventory payload]
    T2 --> T3[Send changes to Shopify]
    T3 --> T4{Push result}
    T4 -->|Success| T5[Mark records synced]
    T4 -->|Partial or failed| T6[Show result and update status]
    T5 --> Z[Refresh page data]
    T6 --> Z

    V --> V1[Create, edit, deactivate, or import master data]
    V1 --> Y
    V --> V2[Sync Shopify taxonomy]
    V2 --> AA

    W --> W1[Create user, change active status, or reset password]
    W1 --> Y
    X --> X1[Read paginated audit history]

    Y --> AA[(Persist data in selected backend)]
    T5 --> AA
    T6 --> AA
    AA --> Z
    Z --> P
```

## Database modes

The app selects one configured backend for a run. SQLite, MySQL, and MongoDB are separate data stores; choosing one does not copy data from another. MongoDB mode uses native collection queries and updates.
