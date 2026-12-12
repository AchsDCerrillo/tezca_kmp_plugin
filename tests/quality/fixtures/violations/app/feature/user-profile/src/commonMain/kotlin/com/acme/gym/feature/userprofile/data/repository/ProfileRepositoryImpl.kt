package com.acme.gym.feature.userprofile.data.repository

import com.acme.gym.feature.userprofile.domain.model.Profile
import com.acme.gym.feature.userprofile.domain.repository.ProfileRepository
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

internal class ProfileRepositoryImpl : ProfileRepository {
    override suspend fun profile(): Profile? = withContext(Dispatchers.IO) {
        try {
            load()
        } catch (e: Exception) {
            null
        }
    }

    suspend fun cached(): Profile? = runCatching { load() }.getOrNull()

    private suspend fun load(): Profile = Profile(1, "Ana")
}
