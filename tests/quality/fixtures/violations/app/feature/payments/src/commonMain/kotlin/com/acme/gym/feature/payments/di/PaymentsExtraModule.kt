package com.acme.gym.feature.payments.di

import org.koin.core.context.startKoin
import org.koin.dsl.module

val paymentsExtraModule = module { }

internal fun bootstrap() = startKoin { modules(paymentsExtraModule) }
